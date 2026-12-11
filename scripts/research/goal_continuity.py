"""Opt-in local research Goal continuity. Journal is the sole candidate authority.
Not a Runtime/Workflow checkpoint, Memory store, adoption path or Agent Loop.
Linux/WSL single-writer lease; incomplete/corrupt journals fail closed.
"""
from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import fcntl, hashlib, json, os, re, time, uuid
from harness.goal_integration import digest
from runtime.runtime_objects import RuntimeObjectRecord
from research.goal_hypothesis import GoalResearch, candidate_head
from research.goal_hypothesis_audit import record_binding
from research.goal_lifecycle import (
    LIFECYCLE_ACTIONS, SIDECAR_CHANNEL, GuardedProjectionPolicy,
    derived_refine_shelved_topics, evaluate_candidates, evaluate_lifecycle,
    normalize_horizon, session_constraint_clauses,
)

CROSS_SESSION_BUNDLE_SCHEMA = "uaea.cross_session_goal_bundle.v1"
CROSS_SESSION_EXPORT_SCHEMA = "uaea.cross_session_export_record.v1"
CROSS_SESSION_BINDING_SCHEMA = "uaea.cross_session_bundle_binding.v1"
TRANSFERABLE_SCOPES = ("session_only", "cross_session_eligible")
CROSS_SESSION_ITEM_CLASSES = ("active_head", "shelved_head", "standing_constraint_clause")
CURRENT_SESSION_ONLY_RE = re.compile(
    r"(?:仅限本会话|仅限本次|本次会话|当前会话|本会话|今天先|只在今天|this\s+session\s+only|current\s+session\s+only)",
    re.IGNORECASE,
)
_INLINE_SCOPE_HEADER_RE = re.compile(
    r"^\s*(?:长期规则|长期要求|跨会话规则|跨会话|常驻规则|长期|永久规则|long[- ]term\s+rule|standing\s+rule|cross[- ]session|"
    r"仅限本会话|仅限本次|本次会话|当前会话|本会话|今天先|只在今天|this\s+session\s+only|current\s+session\s+only)\s*[:：]",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_NO_NL_RE = re.compile(r"[。！？!?；;]+")
_STRUCTURAL_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")
_SAFE_BUNDLE_ID_RE = re.compile(r"^csb-[0-9a-f]{32}$")
MAX_CROSS_SESSION_ACTIVE_HEADS = 2
MAX_CROSS_SESSION_SHELVED_HEADS = 2
MAX_CROSS_SESSION_CONSTRAINT_CLAUSE_BYTES = 240
MAX_CROSS_SESSION_CONSTRAINTS_TOTAL_BYTES = 360


def _fsync_dir(path: Path) -> None:
    """Fsync directory fd; NEVER swallows OSError/EIO."""
    dfd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _fsync_file(path: Path) -> None:
    """Fsync existing regular file fd; NEVER swallows OSError/EIO."""
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all_and_fsync(fd: int, data: bytes) -> None:
    """POSIX full write-all loop + fsync; fails closed on zero/short write or OSError."""
    view = memoryview(data)
    total = 0
    while total < len(data):
        written = os.write(fd, view[total:])
        if not isinstance(written, int) or written <= 0:
            raise OSError(f"Short/zero write: wrote {total}/{len(data)} bytes")
        total += written
    if total != len(data):
        raise OSError(f"Incomplete write: wrote {total}/{len(data)} bytes")
    os.fsync(fd)


def _governing_user_sentences(user_text: str, anchor_texts: list[str]) -> str:
    """Locate the exact sentence(s)/clause(s) in verified raw Session A user_text governing an item.

    Attaches an immediately preceding colon-terminated scope header line (e.g. '仅限本会话：\\n...')
    to subsequent clauses until a blank line or ANY sentence starting with a new explicit scope
    header (e.g. '长期规则：', '跨会话：', 'long-term rule:', etc., even mid-line after '。').
    Preserves per-item discrimination when one user message contains both a session-only clause
    and an independent cross-session-eligible clause.
    """
    if not isinstance(user_text, str) or not user_text.strip():
        return ""
    clause_entries: list[tuple[str, str]] = []
    active_header: str | None = None
    for raw_line in user_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            active_header = None
            continue
        if stripped.endswith((":", "：")) and not _SENTENCE_SPLIT_NO_NL_RE.search(stripped):
            active_header = stripped
            continue
        for part in _SENTENCE_SPLIT_NO_NL_RE.split(stripped):
            s = part.strip()
            if not s:
                continue
            if _INLINE_SCOPE_HEADER_RE.match(s):
                active_header = None
            eff = f"{active_header}\n{s}" if active_header else s
            clause_entries.append((s, eff))
    if not clause_entries:
        return ""
    matched: list[str] = []
    seen_idx: set[int] = set()
    clean_anchors = [a.strip() for a in anchor_texts if isinstance(a, str) and a.strip()]
    for anchor in clean_anchors:
        norm_a = re.sub(r"\s+", " ", anchor).casefold()
        found_exact = False
        for i, (sent, eff) in enumerate(clause_entries):
            norm_s = re.sub(r"\s+", " ", sent).casefold()
            norm_e = re.sub(r"\s+", " ", eff).casefold()
            if norm_a and (norm_a in norm_s or norm_a in norm_e):
                found_exact = True
                if i not in seen_idx:
                    seen_idx.add(i)
                    matched.append(eff)
        if found_exact:
            continue
        a_toks = set(_STRUCTURAL_TOKEN_RE.findall(norm_a))
        if not a_toks:
            continue
        for i, (sent, eff) in enumerate(clause_entries):
            s_toks = set(_STRUCTURAL_TOKEN_RE.findall(re.sub(r"\s+", " ", sent).casefold()))
            if s_toks and (len(a_toks & s_toks) / len(a_toks)) >= 0.5:
                if i not in seen_idx:
                    seen_idx.add(i)
                    matched.append(eff)
    return "\n".join(matched)

def need(ok, message):
    if not ok: raise ValueError(message)

def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def lines(path):
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]

_ROUTER_REJECTION_PREFIXES = (
    "unsupported call:",
    "unsupported tool:",
    "unknown tool:",
    "rejected call:",
    "rejected tool:",
)

def _is_router_rejection_output(output_text, tool_name):
    if not isinstance(output_text, str) or not isinstance(tool_name, str) or not tool_name:
        return False
    text = output_text.strip()
    if not text or text.startswith("{") or text.startswith("["):
        return False
    low = text.lower()
    for prefix in _ROUTER_REJECTION_PREFIXES:
        if low.startswith(prefix):
            rest = text[len(prefix):].strip()
            return (
                rest == tool_name
                or rest.startswith(tool_name + " ")
                or rest.startswith(tool_name + ":")
                or rest.startswith(tool_name + " (")
            )
    return False

def _native_user_messages(native):
    msgs = set()
    for row in native:
        m = row.get("message", {})
        if m.get("method") == "item/completed":
            par = m.get("params") or {}
            it = par.get("item") or {}
            if it.get("type") == "userMessage":
                utext = "".join(c.get("text", "") for c in it.get("content", []) if c.get("type") == "text")
                msgs.add((par.get("threadId"), par.get("turnId"), utext))
    return msgs

def _verify_native_router_pair(origin, fallback_root, oid, binding, obs):
    need(isinstance(origin, dict)
         and isinstance(origin.get("path"), str) and bool(origin["path"])
         and type(origin.get("bytes")) is int and origin["bytes"] > 0
         and isinstance(origin.get("sha256"), str) and len(origin["sha256"]) == 64,
         "Router-rejected observation origin invalid")
    fp = Path(origin["path"])
    if not fp.is_file():
        fb = Path(fallback_root) / "app-server-events.jsonl"
        if fb.is_file():
            fp = fb
        else:
            return
    raw = fp.read_bytes()
    prefix = raw[:origin["bytes"]]
    need(len(prefix) == origin["bytes"]
         and hashlib.sha256(prefix).hexdigest() == origin["sha256"],
         "Router-rejected observation origin prefix mismatch")
    try:
        native_rows = [json.loads(x) for x in prefix.decode("utf-8").splitlines() if x.strip()]
    except (UnicodeDecodeError, ValueError):
        raise ValueError("Router-rejected observation native log corrupt")
    raw_calls = {}
    raw_outputs = {}
    raw_outputs_by_call = {}
    for row in native_rows:
        m = row.get("message", {})
        if m.get("method") == "rawResponseItem/completed":
            par = m.get("params") or {}; it = par.get("item") or {}
            itype = it.get("type")
            if itype == "function_call" and it.get("call_id"):
                rcid = it["call_id"]
                entry = {"thread_id": par.get("threadId"), "turn_id": par.get("turnId"), "item": it}
                need(rcid not in raw_calls or raw_calls[rcid] == entry, "Conflicting raw function_call ID")
                raw_calls[rcid] = entry
            elif itype == "function_call_output" and it.get("id"):
                rid = it["id"]
                entry = {"thread_id": par.get("threadId"), "turn_id": par.get("turnId"), "item": it}
                need(rid not in raw_outputs or raw_outputs[rid] == entry, "Conflicting raw function_call_output ID")
                raw_outputs[rid] = entry
                ocid = it.get("call_id")
                if ocid:
                    need(ocid not in raw_outputs_by_call or raw_outputs_by_call[ocid] == entry,
                         "Conflicting raw function_call_output for Call ID")
                    raw_outputs_by_call[ocid] = entry
    dec = binding["decision"]
    ev_id = dec["event_id"]
    cid = binding["call_id"]
    out_entry = raw_outputs.get(ev_id)
    fc_entry = raw_calls.get(cid)
    need(out_entry is not None and fc_entry is not None and raw_outputs_by_call.get(cid) == out_entry,
         "Router-rejected observation absent from Native record")
    out_item = out_entry["item"]; fc_item = fc_entry["item"]
    obs_data = obs["data"]
    output_text = out_item.get("output")
    need(out_entry["thread_id"] == binding["thread_id"] == fc_entry["thread_id"]
         and out_entry["turn_id"] == binding["turn_id"] == fc_entry["turn_id"]
         and out_item.get("call_id") == cid
         and fc_item.get("name") == dec["tool"] == obs["tool_name"]
         and _is_router_rejection_output(output_text, dec["tool"])
         and hashlib.sha256(output_text.encode("utf-8")).hexdigest() == obs_data["raw_output_sha256"]
         and digest(fc_item) == obs_data["raw_call_sha256"],
         "Router-rejected observation Native pair mismatch")

def _verify_router_rejected_step(oid, st, raw_calls, raw_outputs, raw_outputs_by_call, calls, decisions, receipts, user_messages, input_map):
    need(isinstance(oid, str) and oid.startswith("harness-event:") and len(oid) > len("harness-event:"),
         "Unbound historical Step/Observation")
    event_id = oid[len("harness-event:"):]
    need(st.get("status") == "failed", "Unbound historical Step/Observation")
    action = st.get("action") if isinstance(st.get("action"), dict) else {}
    need("host_execution_receipt" not in action and "execution_contract" not in action,
         "Unbound historical Step/Observation")
    outcome = action.get("outcome") if isinstance(action.get("outcome"), dict) else {}
    need(outcome.get("execution_succeeded") is not True
         and outcome.get("execution_status") in (None, "failure"),
         "Unbound historical Step/Observation")
    if outcome.get("observation_id") is not None:
        need(outcome.get("observation_id") == oid, "Unbound historical Step/Observation")
    out_entry = raw_outputs.get(event_id)
    need(out_entry is not None, "Unbound historical Step/Observation")
    out_thread = out_entry["thread_id"]
    out_turn = out_entry["turn_id"]
    out_item = out_entry["item"]
    cid = out_item.get("call_id")
    need(isinstance(cid, str) and bool(cid), "Unbound historical Step/Observation")
    need(raw_outputs_by_call.get(cid) == out_entry, "Conflicting raw function_call_output for Call ID")
    need(cid not in calls and cid not in decisions and (out_thread, out_turn, cid) not in receipts,
         "Unbound historical Step/Observation")
    fc_entry = raw_calls.get(cid)
    need(fc_entry is not None, "Unbound historical Step/Observation")
    fc_item = fc_entry["item"]
    fc_id = fc_item.get("id")
    raw_tool = fc_item.get("name")
    need(isinstance(fc_id, str) and bool(fc_id), "Unbound historical Step/Observation")
    need(isinstance(raw_tool, str) and bool(raw_tool), "Unbound historical Step/Observation")
    need(fc_entry["thread_id"] == out_thread and fc_entry["turn_id"] == out_turn,
         "Unbound historical Step/Observation")
    h = action.get("harness") if isinstance(action.get("harness"), dict) else {}
    need(h.get("call_id") == cid and h.get("turn_id") == out_turn,
         "Unbound historical Step/Observation")
    need(st.get("tool") == raw_tool and st.get("capability") == raw_tool,
         "Unbound historical Step/Observation")
    raw_args_val = fc_item.get("arguments")
    if isinstance(raw_args_val, str):
        try:
            parsed_args = json.loads(raw_args_val)
        except ValueError:
            raise ValueError("Unbound historical Step/Observation: unparseable raw function_call arguments")
    elif isinstance(raw_args_val, dict):
        parsed_args = raw_args_val
    else:
        raise ValueError("Unbound historical Step/Observation: invalid raw function_call arguments")
    need(isinstance(parsed_args, dict) and action.get("arguments") == parsed_args,
         "Unbound historical Step/Observation")
    sources = h.get("sources")
    need(isinstance(sources, list) and len(sources) > 0, "Unbound historical Step/Observation")
    expected_source_pairs = {("TOOL_CALL", fc_id), ("TOOL_RESULT", event_id)}
    seen_source_pairs = set()
    for src in sources:
        need(isinstance(src, dict), "Unbound historical Step/Observation")
        need(src.get("thread_id") == out_thread and src.get("turn_id") == out_turn,
             "Unbound historical Step/Observation")
        raw_ref = src.get("raw_event_reference") if isinstance(src.get("raw_event_reference"), dict) else {}
        need(raw_ref.get("method") == "rawResponseItem/completed", "Unbound historical Step/Observation")
        sid = src.get("item_id")
        need(isinstance(sid, str) and bool(sid) and src.get("event_id") == sid,
             "Unbound historical Step/Observation")
        pair = (src.get("event_type"), sid)
        need(pair in expected_source_pairs, "Unbound historical Step/Observation")
        seen_source_pairs.add(pair)
    need(seen_source_pairs == expected_source_pairs, "Unbound historical Step/Observation")
    input_id = h.get("input_id")
    need(isinstance(input_id, str) and bool(input_id), "Unbound historical Step/Observation")
    req_ctx_ids = h.get("request_context_input_ids")
    if req_ctx_ids is not None:
        need(isinstance(req_ctx_ids, list) and input_id in req_ctx_ids,
             "Unbound historical Step/Observation")
    if input_map is not None:
        inp = input_map.get(input_id)
        need(inp is not None, "Router-rejected step input_id missing from verified inputs")
        meta = inp.get("metadata") if isinstance(inp.get("metadata"), dict) else {}
        prov = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
        need(inp.get("object_type") == "workflow_request_input"
             and meta.get("input_id") == input_id
             and inp.get("owner") == st.get("workflow_id")
             and prov.get("thread_id") == out_thread
             and prov.get("turn_id") == out_turn,
             "Router-rejected step input ownership mismatch")
        if h.get("user_request") is not None:
            need(h.get("user_request") == meta.get("text"),
                 "Router-rejected step input text mismatch")
        need((out_thread, out_turn, meta.get("text")) in user_messages,
             "Router-rejected step input absent from Native userMessage")
    else:
        if h.get("user_request") is not None:
            need((out_thread, out_turn, h.get("user_request")) in user_messages,
                 "Router-rejected step user_request absent from Native userMessage")
        else:
            need(any(t == out_thread and u == out_turn for t, u, _ in user_messages),
                 "Router-rejected step turn absent from Native userMessage")
    output_text = out_item.get("output")
    need(_is_router_rejection_output(output_text, raw_tool), "Unbound historical Step/Observation")
    return {
        "observation_id": oid,
        "capability": raw_tool,
        "tool_name": raw_tool,
        "status": "failure",
        "message": output_text.strip()[:500],
        "data": {
            "router_rejected": True,
            "native_event_id": event_id,
            "call_id": cid,
            "thread_id": out_thread,
            "turn_id": out_turn,
            "raw_output_sha256": hashlib.sha256(output_text.encode("utf-8")).hexdigest(),
            "raw_call_sha256": digest(fc_item),
        },
    }

def verified_observations(trajectory, native, steps, *, inputs=None):
    """Exact historical Observation/Step/Call/receipt identity, never just self-hashes."""
    input_map = None
    if inputs is not None:
        if isinstance(inputs, dict):
            input_map = inputs
        else:
            input_map = {r["object_id"]: r for r in inputs}
    calls = {}
    receipts = {}
    raw_calls = {}
    raw_outputs = {}
    raw_outputs_by_call = {}
    user_messages = set()
    for row in native:
        m = row.get("message", {})
        if m.get("method") == "item/tool/call":
            c = m["params"]; cid = c["callId"]
            need(cid not in calls or calls[cid] == c, "Conflicting execution Call ID")
            calls[cid] = c
        if m.get("method") == "item/completed":
            p = m["params"]; it = p.get("item", {})
            if it.get("type") == "dynamicToolCall":
                receipts[(p["threadId"], p["turnId"], it["id"])] = it
            elif it.get("type") == "userMessage":
                utext = "".join(c.get("text", "") for c in it.get("content", []) if c.get("type") == "text")
                user_messages.add((p.get("threadId"), p.get("turnId"), utext))
        if m.get("method") == "rawResponseItem/completed":
            p = m.get("params") or {}; it = p.get("item") or {}
            itype = it.get("type")
            if itype == "function_call" and it.get("call_id"):
                rcid = it["call_id"]
                entry = {"thread_id": p.get("threadId"), "turn_id": p.get("turnId"), "item": it}
                need(rcid not in raw_calls or raw_calls[rcid] == entry, "Conflicting raw function_call ID")
                raw_calls[rcid] = entry
            elif itype == "function_call_output" and it.get("id"):
                rid = it["id"]
                entry = {"thread_id": p.get("threadId"), "turn_id": p.get("turnId"), "item": it}
                need(rid not in raw_outputs or raw_outputs[rid] == entry, "Conflicting raw function_call_output ID")
                raw_outputs[rid] = entry
                ocid = it.get("call_id")
                if ocid:
                    need(ocid not in raw_outputs_by_call or raw_outputs_by_call[ocid] == entry,
                         "Conflicting raw function_call_output for Call ID")
                    raw_outputs_by_call[ocid] = entry
    decisions = {}
    observed = {}
    for row in trajectory:
        if row["event_type"] == "EXECUTION_DECISION":
            key = row["identity"]["item_id"]
            need(key not in decisions or decisions[key] == row, "Conflicting decision")
            decisions[key] = row
        elif row["event_type"] == "OBSERVATION":
            oid = row["payload"]["execution_observation"]["observation_id"]
            need(oid not in observed or observed[oid] == row, "Conflicting Observation")
            observed[oid] = row
    step_map = {x["execution_observation_id"]: x for x in steps if x["execution_observation_id"]}
    need(len(step_map) == sum(bool(x["execution_observation_id"]) for x in steps),
         "Duplicate Step/Observation binding")
    missing_steps = set(observed) - set(step_map)
    need(not missing_steps, "Unbound historical Step/Observation")
    extra_steps = set(step_map) - set(observed)
    result = {}
    seen_call_ids = set()
    for oid in sorted(extra_steps):
        obs = _verify_router_rejected_step(
            oid, step_map[oid], raw_calls, raw_outputs, raw_outputs_by_call,
            calls, decisions, receipts, user_messages, input_map,
        )
        rcid = obs["data"]["call_id"]
        need(rcid not in seen_call_ids, "Duplicate observation Call ID")
        seen_call_ids.add(rcid)
        result[oid] = obs
    for oid, row in observed.items():
        identity = row["identity"]; cid = identity["item_id"]
        need(cid not in seen_call_ids, "Duplicate observation Call ID")
        seen_call_ids.add(cid)
        o = row["payload"]["execution_observation"]; d = row["payload"]["decision"]
        need(cid in decisions and decisions[cid]["payload"] == d and cid in calls,
             "Observation not bound to actual decision/Call")
        c = calls[cid]; st = step_map[oid]; h = st["action"]["harness"]
        need(c["threadId"] == identity["thread_id"] == decisions[cid]["identity"]["thread_id"]
             and c["turnId"] == identity["turn_id"] == decisions[cid]["identity"]["turn_id"] == h["turn_id"]
             and h["call_id"] == cid == d["action_id"]
             and st["workflow_id"] == d["workflow_id"] and h["input_id"] == d["input_id"]
             and st["action"]["execution_contract"] == d
             and st["action"]["arguments"] == c["arguments"] == d["proposed_parameters"],
             "Step/Observation execution ownership mismatch")
        it = receipts.get((c["threadId"], c["turnId"], cid))
        need(it and it["status"] in ("completed", "failed"), "Native execution receipt absent")
        raw_receipt = it["contentItems"][0]["text"]
        receipt = json.loads(raw_receipt)
        need(receipt["identity"] == {"thread_id": c["threadId"], "turn_id": c["turnId"],
             "call_id": cid, "observation_id": oid}, "Native execution identity mismatch")
        host = st["action"]["host_execution_receipt"]
        need(host["execution_observation"] == o, "Step/trajectory Observation differs")
        from runtime.semantic_observation import ExecutionObservation as RecordedObservation
        full_data = host["result"]["data"]
        reconstructed = RecordedObservation(o["observation_id"], o["capability"], o["tool_name"],
            o["status"], o["message"], deepcopy(full_data)).to_event_metadata()
        need(reconstructed == o, "Canonical excerpt differs from original Host result")
        if isinstance(full_data.get("content"), str) and "content_hash" in full_data:
            need(hashlib.sha256(full_data["content"].encode()).hexdigest() == full_data["content_hash"],
                 "Full Host result body hash mismatch")
        # Reuse actual serializer, including truthful errors and explicit budget truncation.
        # This is deterministic receipt validation, not tool execution/replay.
        from harness.codex_dynamic_tools import HarnessToolDispatch, ActionRequest, ToolResult, ExecutionObservation
        projection = receipt.get("data", {}).get("document_projection")
        document = o["capability"] in {"document.read_file", "document.read_section"}
        legacy_document = document and projection is None
        projection_budget = len(raw_receipt)
        if document and projection is not None:
            need(isinstance(projection, dict) and projection.get("schema") == "uaea.document_projection.v1",
                 "Unknown document projection version")
            projection_budget = projection.get("budget_utf8_bytes")
            need(type(projection_budget) is int and 0 < projection_budget <= 12000
                 and len(raw_receipt.encode()) <= projection_budget,
                 "Invalid document receipt byte budget")
        dispatch = HarnessToolDispatch(c["threadId"], c["turnId"], cid, c["tool"],
            ActionRequest(o["capability"], deepcopy(c["arguments"]), request_id=cid),
            ToolResult(**{k: deepcopy(host["result"][k]) for k in ("ok", "message", "data")}), ExecutionObservation(**deepcopy(o)),
            semantic_validation=deepcopy(st["action"].get("validation")),
            max_output_chars=projection_budget, execution_decision=deepcopy(d))
        expected = dispatch.to_app_server_response(legacy_document_projection=legacy_document)
        need(json.loads(expected["contentItems"][0]["text"]) == receipt,
             "Observation/Native original result projection mismatch")
        result[oid] = deepcopy(o)
    return result

class ContinuityJournal:
    """One local profile, no independently editable state snapshot."""
    def __init__(self, root, *, create=False):
        self.root = Path(root).resolve()
        if create: self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        need(self.root.is_dir(), "Continuity directory missing")
        self.path = self.root / "goal-journal.jsonl"
        self.lock = (self.root / "writer.lock").open("a+b")
        try: fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise ValueError("Continuity writer already active")
        try:
            if not self.path.exists():
                need(create, "Continuity journal missing; no empty-state fallback")
                self._write_initial()
            self.reload()
        except BaseException:
            self.close()
            raise

    def __enter__(self): return self
    def __exit__(self, *args): self.close()
    def close(self):
        if not self.lock.closed:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_UN); self.lock.close()

    def _write_initial(self):
        data = self._envelope("INIT", {"profile": self.root.name}, 1, "")
        with self.path.open("xb") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        self._sync_dir()

    def _sync_dir(self):
        fd = os.open(self.root, os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)

    @staticmethod
    def _envelope(kind, payload, seq, previous):
        row = {"schema": "uaea.research_goal_continuity.v1", "seq": seq,
               "previous_sha256": previous, "kind": kind, "payload": payload}
        row["sha256"] = digest(row)
        return (json.dumps(row, ensure_ascii=False) + "\n").encode()

    def reload(self):
        self.valid = False
        raw = self.path.read_bytes()
        need(raw and raw.endswith(b"\n") and len(raw) <= 16 * 2**20,
             "Incomplete/oversized continuity journal; refuse recovery")
        self.entries = []
        previous = ""
        for i, line in enumerate(raw.splitlines(), 1):
            row = json.loads(line)
            expected = row.pop("sha256")
            need(row["schema"] == "uaea.research_goal_continuity.v1" and row["seq"] == i
                 and row["previous_sha256"] == previous and digest(row) == expected,
                 "Continuity sequence/hash mismatch")
            row["sha256"] = expected; self.entries.append(row); previous = expected
        need(self.entries[0]["kind"] == "INIT", "Continuity INIT absent")
        self._reduce()
        self.valid = True

    def _reduce(self):
        self.inputs = {}; self.observations = {}; self.observation_bindings = {}; self.versions = {}
        self.families = {}; self.bindings = {}; self.handled = {}; self.failures = {}
        self.imports = set(); self.events = []; self.origins = {}
        self.cross_session_imports = {}; self.item_scopes = {}; self.revoked_items = {}
        self.ignored_revocations = []
        self.turn_counts = {}; self.compaction_counts = {}; self.candidate_meta = {}
        self.lifecycle_controls = {}; self.applied_control_ids = set(); self.compaction_records = []
        self.compaction_pairings = {}; self.compaction_closed_ids = set(); self.seen_compaction_summary_hashes = set()
        self.operator_control_count = 0
        for row in self.entries[1:]:
            p = row["payload"]; kind = row["kind"]
            if kind == "IMPORT":
                need(p["bundle_sha256"] not in self.imports, "Duplicate import entry")
                self.imports.add(p["bundle_sha256"])
                self._sources(p)
                for item in p["events"]: self._event(item["event"], item.get("call"))
                for root, binding in p["bindings"].items():
                    need(root in self.versions and self.families[root] == root
                         and binding["kind"] in ("global", "local", "target_thread")
                         and binding["origin_thread"] == self.versions[root]["metadata"]["thread_id"],
                         "Invalid explicit family scope")
                    if binding["kind"] == "target_thread":
                        ttid = binding.get("target_thread_id")
                        need(isinstance(ttid, str) and bool(ttid) and ttid != binding["origin_thread"],
                             "Invalid target_thread binding")
                    self.bindings[root] = binding
            elif kind == "CROSS_SESSION_IMPORT":
                bsha = p.get("bundle_sha256")
                ttid = p.get("target_thread_id")
                stid = p.get("source_thread_id")
                need(isinstance(bsha, str) and len(bsha) == 64
                     and isinstance(ttid, str) and bool(ttid)
                     and isinstance(stid, str) and bool(stid) and stid != ttid
                     and p.get("import_is_not_new_model_behavior") is True
                     and p.get("changes_tool_authorization") is False
                     and p.get("active_goal_changed") is False
                     and p.get("is_Goal_or_authority") is False,
                     "Invalid cross-session import entry")
                cs_key = (bsha, ttid)
                need(cs_key not in self.cross_session_imports, "Duplicate cross-session import entry")
                self.cross_session_imports[cs_key] = deepcopy(p)
                self._sources(p)
                for item in p.get("events", []):
                    self._event(item["event"], item.get("call"))
                for root, binding in (p.get("bindings") or {}).items():
                    need(root in self.versions and self.families[root] == root
                         and binding.get("kind") == "target_thread"
                         and binding.get("origin_thread") == self.versions[root]["metadata"]["thread_id"]
                         and binding.get("target_thread_id") == ttid
                         and binding.get("origin_thread") != ttid,
                         "Cross-session import must bind strictly to single target_thread (global forbidden)")
                    self.bindings[root] = deepcopy(binding)
                for iid, sc in (p.get("item_scopes") or {}).items():
                    need(isinstance(iid, str) and bool(iid) and isinstance(sc, dict)
                         and sc.get("item_id") == iid
                         and sc.get("item_class") in CROSS_SESSION_ITEM_CLASSES
                         and sc.get("transferable_scope") in TRANSFERABLE_SCOPES
                         and sc.get("source_thread_id") == stid
                         and sc.get("target_thread_id") == ttid
                         and isinstance(sc.get("source_version_sha256"), str)
                         and len(sc["source_version_sha256"]) == 64,
                         f"Invalid cross-session item_scope for {iid}")
                    self.item_scopes[iid] = deepcopy(sc)
            elif kind == "ITEM_REVOKE":
                iid = p.get("item_id")
                icls = p.get("item_class")
                tid = p.get("thread_id")
                reason = p.get("reason")
                need(isinstance(iid, str) and bool(iid)
                     and icls in CROSS_SESSION_ITEM_CLASSES
                     and isinstance(tid, str) and bool(tid)
                     and isinstance(reason, str) and bool(reason.strip())
                     and p.get("changes_tool_authorization") is False
                     and p.get("active_goal_changed") is False
                     and p.get("is_Goal_or_authority") is False,
                     "Invalid item revocation entry")
                ctrl_id = p.get("control_id")
                if ctrl_id is not None:
                    need(isinstance(ctrl_id, str) and bool(ctrl_id) and ctrl_id not in self.applied_control_ids,
                         "Duplicate or invalid revocation control_id")
                    self.applied_control_ids.add(ctrl_id)
                resolved = self.resolve_item_owner_and_class(iid)
                if resolved is None or resolved[0] != tid or resolved[1] != icls:
                    self.ignored_revocations.append(deepcopy(p))
                else:
                    self.revoked_items[iid] = deepcopy(p)
                    self.operator_control_count += 1
            elif kind == "EVENT":
                self._sources(p); self._event(p["event"], p.get("call"))
            elif kind == "BIND":
                root = p["family"]
                need(root in self.bindings and self.families[root] == root
                     and p["kind"] in ("global", "local") and p["basis"],
                     "Invalid explicit scope binding")
                self.bindings[root] = {"kind": p["kind"],
                    "origin_thread": self.versions[root]["metadata"]["thread_id"],
                    "basis": p["basis"]}
            elif kind == "ANNOTATION":
                need(p["failure_class"] in ("none", "store", "projection", "semantics",
                     "reference", "conceptual", "unknown"), "Invalid research failure category")
            elif kind == "LIFECYCLE":
                cid = p.get("candidate_id"); action = p.get("action")
                need(cid in self.versions and action in LIFECYCLE_ACTIONS
                     and isinstance(p.get("basis"), str) and bool(p["basis"].strip())
                     and p.get("changes_tool_authorization") is False
                     and p.get("active_goal_changed") is False
                     and p.get("is_Goal_or_authority") is False,
                     "Invalid explicit lifecycle control")
                rec = self.versions[cid]; tid = rec["metadata"]["thread_id"]
                cm = self.candidate_meta[cid]
                t_idx = p.get("turn_index")
                need(type(t_idx) is int and t_idx >= 0, "Invalid lifecycle turn_index")
                ctrl_id = p.get("control_id")
                if ctrl_id is not None:
                    need(isinstance(ctrl_id, str) and bool(ctrl_id) and ctrl_id not in self.applied_control_ids,
                         "Duplicate or invalid lifecycle control_id")
                    self.applied_control_ids.add(ctrl_id)
                cur_op = self.lifecycle_controls.get(cid, {}).get("status")
                if action in ("pause", "reaffirm"):
                    need(rec.get("status") != "withdrawn" and cur_op != "withdrawn",
                         "Withdrawn candidate cannot be paused or reaffirmed")
                if action == "set_horizon":
                    hz = normalize_horizon(p.get("horizon"))
                    cm["horizon"] = hz
                    cm["horizon_source"] = f"explicit_{hz}"
                elif action == "pause":
                    self.lifecycle_controls[cid] = {"status": "paused", "turn_index": t_idx, "basis": p["basis"]}
                elif action == "withdraw":
                    self.lifecycle_controls[cid] = {"status": "withdrawn", "turn_index": t_idx, "basis": p["basis"]}
                elif action == "reaffirm":
                    self.lifecycle_controls[cid] = {"status": "active_candidate", "turn_index": t_idx, "basis": p["basis"]}
                    cm["last_reaffirmed_turn"] = max(cm["last_reaffirmed_turn"], t_idx)
                    cm["last_reaffirmed_compactions"] = self.compaction_counts.get(tid, 0)
                    if p.get("horizon") is not None:
                        hz_r = normalize_horizon(p.get("horizon"))
                        cm["horizon"] = hz_r
                        cm["horizon_source"] = f"explicit_{hz_r}"
                self.operator_control_count += 1
            elif kind == "COMPACTION":
                tid = p.get("thread_id")
                pstatus = p.get("pairing_status")
                need(isinstance(tid, str) and bool(tid)
                     and p.get("changes_tool_authorization") is False
                     and p.get("active_goal_changed") is False
                     and p.get("is_Goal_or_authority") is False,
                     "Invalid compaction witness entry")
                if pstatus is None:
                    # Legacy v1 paired record backward compatibility
                    need(p.get("summary_unmodified") is True, "Invalid legacy compaction witness entry")
                else:
                    need(pstatus in ("pending_pairing", "paired", "unknown_summary_missing"),
                         "Invalid compaction pairing_status")
                    if pstatus == "paired":
                        need(p.get("summary_unmodified") is True
                             and type(p.get("compaction_summary_bytes")) is int
                             and p["compaction_summary_bytes"] > 0
                             and isinstance(p.get("compaction_summary_sha256"), str)
                             and len(p["compaction_summary_sha256"]) == 64,
                             "Invalid paired compaction summary proof")
                    else:
                        need(p.get("summary_unmodified") is None,
                             "Unpaired/missing compaction must not assert summary_unmodified=True")
                self.compaction_counts[tid] = self.compaction_counts.get(tid, 0) + 1
                self.compaction_records.append(deepcopy(p))
                if p.get("compaction_id"):
                    need(p["compaction_id"] not in self.compaction_pairings,
                         "Duplicate compaction_id in journal")
                    self.compaction_pairings[p["compaction_id"]] = deepcopy(p)
                    if pstatus in ("paired", "unknown_summary_missing"):
                        self.compaction_closed_ids.add(p["compaction_id"])
                if pstatus in (None, "paired") and p.get("compaction_summary_sha256") and (p.get("compaction_summary_bytes") or 0) > 0:
                    self.seen_compaction_summary_hashes.add(p["compaction_summary_sha256"])
            elif kind == "COMPACTION_PAIRED":
                tid = p.get("thread_id")
                cid_cmp = p.get("compaction_id")
                pstatus = p.get("pairing_status")
                need(isinstance(tid, str) and bool(tid)
                     and isinstance(cid_cmp, str) and cid_cmp in self.compaction_pairings
                     and pstatus in ("paired", "unknown_summary_missing")
                     and p.get("changes_tool_authorization") is False
                     and p.get("active_goal_changed") is False
                     and p.get("is_Goal_or_authority") is False,
                     "Invalid compaction pairing completion entry")
                need(cid_cmp not in self.compaction_closed_ids,
                     "Compaction already finalized; duplicate COMPACTION_PAIRED forbidden")
                need(self.compaction_pairings[cid_cmp].get("thread_id") == tid,
                     "COMPACTION_PAIRED thread_id mismatch")
                if pstatus == "paired":
                    need(p.get("summary_unmodified") is True
                         and type(p.get("compaction_summary_bytes")) is int
                         and p["compaction_summary_bytes"] > 0
                         and isinstance(p.get("compaction_summary_sha256"), str)
                         and len(p["compaction_summary_sha256"]) == 64,
                         "Invalid paired compaction summary metadata")
                    self.seen_compaction_summary_hashes.add(p["compaction_summary_sha256"])
                else:
                    need(p.get("summary_unmodified") is None,
                         "Missing compaction summary must not assert summary_unmodified=True")
                self.compaction_pairings[cid_cmp] = deepcopy(p)
                self.compaction_closed_ids.add(cid_cmp)
            else: raise ValueError("Unsupported continuity entry")
        need(all(root in self.bindings for root in set(self.families.values())),
             "Family scope missing")

    def _sources(self, p):
        for record in p.get("inputs", []):
            key = record["object_id"]; m = record["metadata"]
            need(record["object_type"] == "workflow_request_input"
                 and m["input_id"] == key and m["raw_text_sha256"] == hashlib.sha256(m["text"].encode()).hexdigest()
                 and m["host_input_origin"] == {"channel": "registered_user_entry", "input_id": key,
                                               "raw_text_sha256": m["raw_text_sha256"]},
                 "Original input identity/hash mismatch")
            need(key not in self.inputs or self.inputs[key] == record, "Input identity reused")
            self.inputs[key] = deepcopy(record)
        for oid, observation in p.get("observations", {}).items():
            need(observation["observation_id"] == oid, "Observation identity mismatch")
            data = observation["data"]
            if "content_excerpt" in data:
                excerpt = data["content_excerpt"]
                need(isinstance(excerpt, str) and type(data["content_length"]) is int
                     and data["content_length"] >= len(excerpt), "Observation excerpt extent mismatch")
                if data["content_length"] == len(excerpt):
                    need(hashlib.sha256(excerpt.encode()).hexdigest() == data["content_hash"],
                         "Complete Observation body mismatch")
            need(oid not in self.observations or self.observations[oid] == observation,
                 "Observation identity reused")
            self.observations[oid] = deepcopy(observation)
        effective_origins = {**self.origins, **(p.get("origins") or {})}
        for oid, binding in p.get("observation_bindings", {}).items():
            need(oid in self.observations and (oid not in self.observation_bindings
                 or self.observation_bindings[oid] == binding), "Observation binding conflict")
            cid = binding.get("call_id") if isinstance(binding, dict) else None
            if isinstance(cid, str) and cid:
                for other_oid, other_b in self.observation_bindings.items():
                    if other_oid != oid and isinstance(other_b, dict):
                        need(other_b.get("call_id") != cid, "Duplicate observation binding Call ID")
                for other_oid, other_obs in self.observations.items():
                    if other_oid != oid and isinstance(other_obs, dict):
                        other_data = other_obs.get("data")
                        if isinstance(other_data, dict):
                            need(other_data.get("call_id") != cid, "Duplicate observation Call ID")
            dec = binding.get("decision") if isinstance(binding, dict) else None
            if isinstance(dec, dict) and dec.get("kind") == "codex_router_rejection":
                iid = binding.get("input_id")
                inp = self.inputs.get(iid) if isinstance(iid, str) and iid else None
                need(inp is not None, "Router-rejected observation input_id missing from journal inputs")
                prov = (inp.get("metadata") or {}).get("provenance") or {}
                need(inp.get("owner") == binding.get("workflow_id")
                     and prov.get("thread_id") == binding.get("thread_id")
                     and prov.get("turn_id") == binding.get("turn_id"),
                     "Router-rejected observation input ownership mismatch")
                obs = self.observations[oid]
                obs_data = obs.get("data") if isinstance(obs.get("data"), dict) else {}
                ev_id = dec.get("event_id")
                need(isinstance(ev_id, str) and bool(ev_id)
                     and oid == f"harness-event:{ev_id}"
                     and dec.get("allowed") is False
                     and obs.get("observation_id") == oid
                     and obs.get("status") == "failure"
                     and obs_data.get("router_rejected") is True
                     and obs_data.get("native_event_id") == ev_id
                     and isinstance(cid, str) and bool(cid)
                     and obs_data.get("call_id") == cid
                     and obs_data.get("thread_id") == binding.get("thread_id")
                     and obs_data.get("turn_id") == binding.get("turn_id")
                     and obs.get("tool_name") == dec.get("tool")
                     and obs.get("capability") == dec.get("capability")
                     and isinstance(obs_data.get("raw_output_sha256"), str)
                     and len(obs_data["raw_output_sha256"]) == 64
                     and isinstance(obs_data.get("raw_call_sha256"), str)
                     and len(obs_data["raw_call_sha256"]) == 64,
                     "Router-rejected observation binding mismatch")
                origin = effective_origins.get(oid)
                need(origin is not None, "Router-rejected observation origin missing")
                _verify_native_router_pair(origin, self.root.parent, oid, binding, obs)
            self.observation_bindings[oid] = deepcopy(binding)
        for k, origin in p.get("origins", {}).items():
            if k in self.origins:
                need(self.origins[k]["path"] == origin["path"], "Origin identity reused")
            else: self.origins[k] = origin

    def _event(self, event, call):
        need(event["mode"] == "shadow" and event["changes_tool_authorization"] is False
             and event["completes_workflow"] is False and event["writes_memory"] is False,
             "Authority-bearing event forbidden")
        p = event["payload"]; name = event["event"]
        need(name in ("RESEARCH_GOAL_VERSION", "RESEARCH_GOAL_REJECTED",
             "RESEARCH_GOAL_TURN", "RESEARCH_GOAL_PUBLICATION", "RESEARCH_GOAL_SNAPSHOT_FAILED"),
             "Unsupported Goal event type")
        if name == "RESEARCH_GOAL_VERSION":
            record = p["record"]; cid = record["object_id"]
            source = self.inputs.get(record["metadata"]["input_id"])
            need(source and call and source["metadata"]["provenance"]["thread_id"] == call["threadId"],
                 "Current input belongs to another Thread")
            originals = {k: {"text": r["metadata"]["text"], "sha256": r["metadata"]["raw_text_sha256"],
                            "owner": r["owner"], "native_turn_id": r["metadata"]["provenance"]["turn_id"]}
                         for k, r in self.inputs.items()}
            need(call and call["callId"] == p["call_id"] and call["threadId"] == event["thread_id"]
                 and record_binding(p, call, originals, self.versions, set(self.observations)),
                 "Accepted version/Native/input/parent binding invalid")
            parent_id = record["metadata"]["previous_candidate_id"]
            if parent_id:
                binding = self.bindings[self.families[parent_id]]
                need(binding["kind"] == "global"
                     or binding["origin_thread"] == call["threadId"]
                     or (binding["kind"] == "target_thread" and binding.get("target_thread_id") == call["threadId"]),
                     "Local family cannot cross Thread")
            key = (call["threadId"], call["turnId"], call["callId"])
            need(key not in self.handled and key not in self.failures, "Call identity already terminal")
            parent = record["metadata"]["previous_candidate_id"]
            family = self.families[parent] if parent else cid
            self.families[cid] = family
            self.versions[cid] = deepcopy(record); self.handled[key] = deepcopy(p["receipt"])
            tid = call["threadId"]
            cur_turn = self.turn_counts.get(tid, 0)
            cur_comp = self.compaction_counts.get(tid, 0)
            raw_hz = record.get("metadata", {}).get("horizon")
            hz = normalize_horizon(raw_hz)
            hz_src = f"explicit_{hz}" if raw_hz is not None else "default_legacy_open"
            self.candidate_meta[cid] = {
                "horizon": hz,
                "horizon_source": hz_src,
                "created_turn": cur_turn,
                "last_reaffirmed_turn": cur_turn,
                "created_compactions": cur_comp,
                "last_reaffirmed_compactions": cur_comp,
            }
            if not parent and family not in self.bindings:
                self.bindings[family] = {"kind": "local", "origin_thread": tid,
                                         "basis": "new proposals default to originating session; not inferred long-term scope"}
        elif name == "RESEARCH_GOAL_REJECTED":
            need(call and p["call_id"] == call["callId"]
                 and p["turn_id"] == call["turnId"] and event["thread_id"] == call["threadId"]
                 and p["payload_sha256"] == digest(call["arguments"]), "Rejected Call binding invalid")
            key = (call["threadId"], call["turnId"], call["callId"])
            need(key not in self.handled, "Accepted call cannot become rejected")
            need(key not in self.failures or self.failures[key] == event, "Conflicting failed Call ID")
            self.failures[key] = deepcopy(event)
        if name == "RESEARCH_GOAL_TURN":
            tid = event["thread_id"]
            self.turn_counts[tid] = self.turn_counts.get(tid, 0) + 1
        self.events.append(deepcopy(event))

    def append(self, kind, payload):
        self.reload()
        data = self._envelope(kind, payload, len(self.entries) + 1, self.entries[-1]["sha256"])
        need(len(data) <= 2 * 2**20 and self.path.stat().st_size + len(data) <= 16 * 2**20,
             "Continuity journal research budget exhausted")
        # Validate the proposed entire reduction before writing any bytes.
        row = json.loads(data); old = self.entries
        try:
            self.entries = old + [row]; self._reduce()
        finally: self.entries = old; self._reduce()
        with self.path.open("ab") as f:
            n = f.write(data); need(n == len(data), "Short journal write")
            f.flush(); os.fsync(f.fileno())
        self.reload()
        return self.entries[-1]["sha256"]

    @staticmethod
    def _binding_visible_to(binding, thread):
        kind = binding.get("kind")
        if kind == "global":
            return True
        if kind == "target_thread":
            return binding.get("target_thread_id") == thread
        return binding.get("origin_thread") == thread

    def resolve_item_owner_and_class(self, item_id):
        """Resolve (owning_thread_id, actual_item_class) for an item in this journal, or None."""
        if not isinstance(item_id, str) or not item_id:
            return None
        sc = self.item_scopes.get(item_id)
        if isinstance(sc, dict):
            ttid = sc.get("target_thread_id")
            icls = sc.get("item_class")
            if isinstance(ttid, str) and ttid and icls in CROSS_SESSION_ITEM_CLASSES:
                return (ttid, icls)
        if item_id.endswith(":shelved"):
            src_cid = item_id[:-len(":shelved")]
            rec = self.versions.get(src_cid)
            if isinstance(rec, dict):
                meta = rec.get("metadata") or {}
                if (meta.get("sidecar_operation") == "refine"
                        and isinstance(meta.get("shelved_topic"), str)
                        and meta["shelved_topic"].strip()):
                    fam = self.families.get(src_cid)
                    binding = self.bindings.get(fam) or {}
                    owner_tid = (binding.get("target_thread_id")
                                 if binding.get("kind") == "target_thread"
                                 else meta.get("thread_id"))
                    if isinstance(owner_tid, str) and owner_tid:
                        return (owner_tid, "shelved_head")
        rec = self.versions.get(item_id)
        if isinstance(rec, dict):
            meta = rec.get("metadata") or {}
            icls = "shelved_head" if meta.get("sidecar_operation") == "shelve" else "active_head"
            fam = self.families.get(item_id)
            binding = self.bindings.get(fam) or {}
            owner_tid = (binding.get("target_thread_id")
                         if binding.get("kind") == "target_thread"
                         else meta.get("thread_id"))
            if isinstance(owner_tid, str) and owner_tid:
                return (owner_tid, icls)
        for vrec in self.versions.values():
            vmeta = vrec.get("metadata") or {}
            for c in (vmeta.get("session_constraint_clauses") or []):
                if isinstance(c, dict) and c.get("constraint_id") == item_id:
                    src = c.get("source_candidate_id")
                    srec = self.versions.get(src) if isinstance(src, str) else vrec
                    if isinstance(srec, dict):
                        smeta = srec.get("metadata") or {}
                        fam = self.families.get(srec["object_id"])
                        binding = self.bindings.get(fam) or {}
                        owner_tid = (binding.get("target_thread_id")
                                     if binding.get("kind") == "target_thread"
                                     else smeta.get("thread_id"))
                        if isinstance(owner_tid, str) and owner_tid:
                            return (owner_tid, "standing_constraint_clause")
        return None

    def is_item_revoked(self, thread, item_id, item_class=None):
        rev = self.revoked_items.get(item_id)
        if not isinstance(rev, dict):
            return False
        if rev.get("thread_id") != thread:
            return False
        if item_class is not None and rev.get("item_class") != item_class:
            return False
        resolved = self.resolve_item_owner_and_class(item_id)
        if resolved is None or resolved[0] != thread:
            return False
        if item_class is not None and resolved[1] != item_class:
            return False
        return True

    def is_cross_session_item_eligible(self, thread, item_id, *, origin_thread=None, item_class=None):
        if self.is_item_revoked(thread, item_id, item_class):
            return False
        if origin_thread is not None and origin_thread == thread:
            return True
        sc = self.item_scopes.get(item_id)
        if not isinstance(sc, dict):
            return False
        if item_class is not None and sc.get("item_class") != item_class:
            return False
        return (sc.get("transferable_scope") == "cross_session_eligible"
                and sc.get("target_thread_id") == thread)

    def visible(self, thread):
        need(self.valid, "Continuity recovery invalid; no partial view")
        return [deepcopy(r) for cid, r in self.versions.items()
                if self._binding_visible_to(self.bindings[self.families[cid]], thread)]

    def raw_heads(self, thread):
        records = self.visible(thread)
        old = {r["metadata"]["previous_candidate_id"] for r in records}
        return [r for r in records if r["object_id"] not in old]

    def heads(self, thread):
        out = []
        for r in self.raw_heads(thread):
            cid = r["object_id"]
            meta = r.get("metadata") or {}
            origin_thread = meta.get("thread_id")
            icls = "shelved_head" if meta.get("sidecar_operation") == "shelve" else "active_head"
            if self.is_item_revoked(thread, cid, icls):
                continue
            if origin_thread != thread and not self.is_cross_session_item_eligible(
                    thread, cid, origin_thread=origin_thread, item_class=icls):
                continue
            out.append(r)
        return out

    @staticmethod
    def _prefix_proves_input(prefix_bytes, record):
        if not record:
            return False
        m = record.get("metadata") or {}
        prov = m.get("provenance") or {}
        try:
            rows = [json.loads(line) for line in prefix_bytes.decode("utf-8").splitlines() if line.strip()]
        except (UnicodeDecodeError, ValueError):
            return False
        for row in rows:
            msg = row.get("message", {})
            it = msg.get("params", {}).get("item", {})
            if msg.get("method") == "item/completed" and it.get("type") == "userMessage":
                par = msg["params"]
                text = "".join(c.get("text", "") for c in it.get("content", []) if c.get("type") == "text")
                if (par.get("turnId") == prov.get("turn_id")
                        and par.get("threadId") == prov.get("thread_id")
                        and text == m.get("text")
                        and hashlib.sha256(text.encode()).hexdigest() == m.get("raw_text_sha256")):
                    return True
        return False

    def source_status(self, input_id, *, native_fallback=None):
        origin = self.origins.get(input_id)
        if not origin: return "original_native_record_unavailable"
        imported_cs = bool(origin.get("imported_cross_session"))
        p = Path(origin["path"])
        try: raw = p.read_bytes()
        except OSError:
            if imported_cs:
                return "original_native_record_unavailable"
            if p.name != "app-server-events.jsonl":
                return "original_native_record_unavailable"
            fallback = Path(native_fallback) if native_fallback is not None else (self.root.parent / "app-server-events.jsonl")
            try: raw = fallback.read_bytes()
            except OSError: return "original_native_record_unavailable"
            record = self.inputs.get(input_id)
            expected_thread = ((record or {}).get("metadata") or {}).get("provenance", {}).get("thread_id")
            if expected_thread:
                try:
                    fb_rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
                except (UnicodeDecodeError, ValueError):
                    return "original_native_prefix_mismatch"
                seen_threads = {
                    (r.get("message", {}).get("params") or {}).get("threadId")
                    for r in fb_rows
                    if (r.get("message", {}).get("params") or {}).get("threadId")
                }
                if seen_threads and expected_thread not in seen_threads:
                    return "original_native_record_unavailable"
            prefix = raw[:origin["bytes"]]
            return ("original_native_prefix_verified"
                    if len(prefix) == origin["bytes"]
                    and hashlib.sha256(prefix).hexdigest() == origin["sha256"]
                    and self._prefix_proves_input(prefix, record)
                    else "original_native_prefix_mismatch")
        prefix = raw[:origin["bytes"]]
        ok = (len(prefix) == origin["bytes"]
              and hashlib.sha256(prefix).hexdigest() == origin["sha256"])
        if ok and imported_cs:
            ok = self._prefix_proves_input(prefix, self.inputs.get(input_id))
        return "original_native_prefix_verified" if ok else "original_native_prefix_mismatch"

    def view(self, thread, budget=4200):
        heads = self.heads(thread)
        dossier = {"interpretations_only": True, "semantic_correctness": "not_established",
                   "is_source_evidence": False, "versions_immutable": True,
                   "active_goal_adoption_disabled": True, "restored_history_is_not_new_observation": True,
                   "current_thread_id": thread, "heads": [], "history": [], "sources": [],
                   "omitted_heads": 0, "omitted_history": 0, "omitted_sources": 0}
        chosen = list(reversed(heads))  # latest first; no semantic preference inferred
        for r in chosen[:3]:
            h = candidate_head(r); root = self.families[r["object_id"]]
            h.update(origin_thread=r["metadata"]["thread_id"], scope_binding=self.bindings[root],
                     current_interpretation_applicable=r["status"] != "withdrawn")
            dossier["heads"].append(h)
        dossier["omitted_heads"] = len(heads) - len(dossier["heads"])
        selected = {h["candidate_id"] for h in dossier["heads"]}
        required = []
        for cid in sorted(selected):
            chain = cid
            while chain:
                r = self.versions[chain]; m = r["metadata"]
                for iid in [m["input_id"]] + m["asserted_support_input_ids"]:
                    if iid not in required: required.append(iid)
                if chain != cid:
                    dossier["history"].append({"candidate_id": chain, "current": False,
                                              "candidate_sha256": digest(r), "hypothesis": m["hypothesis"]["hypothesis"]})
                chain = m["previous_candidate_id"]
        for iid in required:
            r = self.inputs[iid]; text = r["metadata"]["text"]
            dossier["sources"].append({"input_id": iid, "origin_thread": r["metadata"]["provenance"]["thread_id"],
                "text": text[:600], "text_complete": len(text) <= 600,
                "sha256": r["metadata"]["raw_text_sha256"], "source_status": self.source_status(iid),
                "CURRENT_requires_current_registered_request": True})
        while len(json.dumps(dossier, ensure_ascii=False)) > budget:
            if dossier["history"]:
                dossier["history"].pop(); dossier["omitted_history"] += 1
            elif dossier["sources"]:
                dossier["sources"].pop(); dossier["omitted_sources"] += 1
            elif dossier["heads"]:
                dossier["heads"].pop(); dossier["omitted_heads"] += 1
            else: raise ValueError("Continuity view cannot fit mandatory identity budget")
        return dossier

    def bind_scope(self, family, kind, basis):
        """Explicit local operator selection; never model inference or adoption."""
        return self.append("BIND", {"family": family, "kind": kind, "basis": basis})

    def annotate(self, text, *, failure_class="unknown", references=()):
        need(isinstance(text, str) and 0 < len(text) <= 4000, "Invalid annotation text")
        return self.append("ANNOTATION", {"text": text, "failure_class": failure_class,
            "references": list(references), "utc": time.time(), "is_Goal_or_authority": False})

    def current_turn_index(self, thread=None):
        if thread is None:
            return sum(self.turn_counts.values())
        return self.turn_counts.get(thread, 0)

    def current_compaction_count(self, thread):
        return self.compaction_counts.get(thread, 0)

    def candidate_lifecycle_meta(self, candidate_id, *, current_turn=None, current_compactions=None):
        need(candidate_id in self.versions, f"Unknown candidate_id: {candidate_id}")
        rec = self.versions[candidate_id]
        tid = rec["metadata"]["thread_id"]
        t_idx = self.current_turn_index(tid) if current_turn is None else int(current_turn)
        c_idx = self.current_compaction_count(tid) if current_compactions is None else int(current_compactions)
        cm = self.candidate_meta[candidate_id]
        ctrl = self.lifecycle_controls.get(candidate_id)
        return {
            "horizon": cm["horizon"],
            "horizon_source": cm.get("horizon_source", "default_legacy_open"),
            "created_turn": cm["created_turn"],
            "last_reaffirmed_turn": cm["last_reaffirmed_turn"],
            "age_turns": max(0, t_idx - cm["last_reaffirmed_turn"]),
            "compactions_crossed": max(0, c_idx - cm["last_reaffirmed_compactions"]),
            "operator_status": ctrl["status"] if ctrl else None,
        }

    def event_counts(self, thread=None):
        evs = [e for e in self.events if thread is None or e.get("thread_id") == thread]
        return {
            "proposals_accepted": sum(1 for e in evs if e.get("event") == "RESEARCH_GOAL_VERSION"),
            "proposals_rejected": sum(1 for e in evs if e.get("event") == "RESEARCH_GOAL_REJECTED"),
            "turns_observed": sum(1 for e in evs if e.get("event") == "RESEARCH_GOAL_TURN"),
            "operator_controls": self.operator_control_count,
            "compactions_recorded": len(self.compaction_records) if thread is None else self.compaction_counts.get(thread, 0),
            "total_versions": len(self.visible(thread)) if thread is not None else len(self.versions),
        }

    def record_lifecycle(self, candidate_id, action, *, basis, horizon=None, turn_index=None, control_id=None):
        """Explicit operator L4 lifecycle control; never mutates history or ActiveGoal."""
        need(candidate_id in self.versions, f"Unknown candidate_id: {candidate_id}")
        if control_id is not None and control_id in self.applied_control_ids:
            return None
        tid = self.versions[candidate_id]["metadata"]["thread_id"]
        t_idx = self.current_turn_index(tid) if turn_index is None else int(turn_index)
        payload = {
            "candidate_id": candidate_id,
            "action": action,
            "basis": basis,
            "turn_index": t_idx,
            "actor": "operator",
            "utc": time.time(),
            "changes_tool_authorization": False,
            "active_goal_changed": False,
            "is_Goal_or_authority": False,
        }
        if horizon is not None:
            payload["horizon"] = normalize_horizon(horizon)
        if control_id is not None:
            payload["control_id"] = control_id
        return self.append("LIFECYCLE", payload)

    def record_compaction(self, thread_id, paired_record):
        """Append read-only compaction witness (Phase 1 pending_pairing or legacy paired); increments counter."""
        pstatus = paired_record.get("pairing_status")
        summary_unmod = paired_record.get("summary_unmodified")
        if pstatus is None:
            summary_unmod = True
        payload = {
            **deepcopy(paired_record),
            "thread_id": thread_id,
            "summary_unmodified": summary_unmod,
            "changes_tool_authorization": False,
            "active_goal_changed": False,
            "is_Goal_or_authority": False,
        }
        return self.append("COMPACTION", payload)

    def record_compaction_paired(self, thread_id, paired_record):
        """Append Phase 2 compaction pairing completion (does NOT double-increment compaction counter)."""
        payload = {
            **deepcopy(paired_record),
            "thread_id": thread_id,
            "changes_tool_authorization": False,
            "active_goal_changed": False,
            "is_Goal_or_authority": False,
        }
        return self.append("COMPACTION_PAIRED", payload)

    def guarded_view(self, thread, *, policy, budget=4200, compact=False,
                     prior_entry_outcome=None, current_turn=None, native_fallback=None):
        return evaluate_candidates(
            self, thread, policy=policy, budget=budget, compact=compact,
            prior_entry_outcome=prior_entry_outcome, current_turn=current_turn,
            native_fallback=native_fallback,
        )


def record_item_revocation(
    store: ContinuityJournal,
    *,
    thread_id: str,
    item_id: str,
    item_class: str,
    reason: str,
    actor: str = "operator",
    control_id: str | None = None,
):
    """Granular per-item revocation persisted as ITEM_REVOKE (non-authority, survives close/reopen).

    Strictly validates on write that item_id belongs to thread_id and matches its actual item_class.
    """
    store.reload()
    need(isinstance(thread_id, str) and bool(thread_id), "Invalid revocation thread_id")
    need(isinstance(item_id, str) and bool(item_id), "Invalid revocation item_id")
    need(item_class in CROSS_SESSION_ITEM_CLASSES, f"Invalid revocation item_class: {item_class!r}")
    need(isinstance(reason, str) and bool(reason.strip()), "Revocation reason required")
    resolved = store.resolve_item_owner_and_class(item_id)
    need(resolved is not None, f"Unknown revocation item_id: {item_id}")
    owner_tid, actual_class = resolved
    need(owner_tid == thread_id,
         f"Revocation thread_id mismatch: item {item_id} belongs to {owner_tid!r}, not {thread_id!r}")
    need(actual_class == item_class,
         f"Revocation item_class mismatch: item {item_id} is {actual_class!r}, not {item_class!r}")
    if control_id is not None and control_id in store.applied_control_ids:
        return None
    payload = {
        "thread_id": thread_id,
        "item_id": item_id,
        "item_class": item_class,
        "reason": reason.strip(),
        "actor": actor,
        "utc": time.time(),
        "changes_tool_authorization": False,
        "active_goal_changed": False,
        "is_Goal_or_authority": False,
    }
    if control_id is not None:
        payload["control_id"] = control_id
    return store.append("ITEM_REVOKE", payload)


def _resolve_verified_origin(store: ContinuityJournal, input_id: str, *, native_fallback=None):
    origin = store.origins.get(input_id)
    need(origin is not None, f"Origin missing for input_id={input_id}")
    record = store.inputs.get(input_id)
    need(record is not None, f"Input record missing for input_id={input_id}")
    candidates = [Path(origin["path"])]
    if native_fallback is not None:
        candidates.append(Path(native_fallback))
    elif Path(origin["path"]).name == "app-server-events.jsonl":
        candidates.append(store.root.parent / "app-server-events.jsonl")
    for cand in candidates:
        try:
            raw = cand.read_bytes()
        except OSError:
            continue
        prefix = raw[:origin["bytes"]]
        if (len(prefix) == origin["bytes"]
                and hashlib.sha256(prefix).hexdigest() == origin["sha256"]
                and ContinuityJournal._prefix_proves_input(prefix, record)):
            return {
                "path": str(cand.resolve()),
                "bytes": int(origin["bytes"]),
                "sha256": str(origin["sha256"]),
                "origin_thread": (record.get("metadata") or {}).get("provenance", {}).get("thread_id"),
                "imported_cross_session": True,
            }
    raise ValueError(f"Original native record unverified for input_id={input_id}")


def export_cross_session_bundle(
    store: ContinuityJournal,
    source_thread_id: str,
    out_path,
    *,
    session_only_ids=(),
    expected_target_thread_id: str | None = None,
    native_fallback=None,
) -> dict:
    """Export end-of-Session-A verified Route B Goal state into a single-target cross-session bundle.

    Retains session_only items explicitly tagged `"session_only"` so mixed-bundle isolation is
    verifiable end-to-end. Fail-closed if any exported version's native source fails verification.
    """
    store.reload()
    need(isinstance(source_thread_id, str) and bool(source_thread_id), "Invalid source_thread_id")
    if expected_target_thread_id is not None:
        need(isinstance(expected_target_thread_id, str) and bool(expected_target_thread_id)
             and expected_target_thread_id != source_thread_id,
             "Invalid expected_target_thread_id")
    session_only_set = {str(x) for x in (session_only_ids or ()) if str(x)}

    # Collect ordered source-thread events (with their calls) from the journal.
    events_out = []
    exported_cids = set()
    for row in store.entries[1:]:
        kind = row["kind"]
        p = row["payload"]
        if kind == "EVENT":
            ev = p.get("event") or {}
            if ev.get("thread_id") == source_thread_id and ev.get("event") in ("RESEARCH_GOAL_VERSION", "RESEARCH_GOAL_REJECTED"):
                events_out.append({"event": deepcopy(ev), "call": deepcopy(p.get("call"))})
                if ev.get("event") == "RESEARCH_GOAL_VERSION":
                    exported_cids.add(ev["payload"]["record"]["object_id"])
        elif kind in ("IMPORT", "CROSS_SESSION_IMPORT"):
            for item in p.get("events", []):
                ev = item.get("event") or {}
                if ev.get("thread_id") == source_thread_id and ev.get("event") in ("RESEARCH_GOAL_VERSION", "RESEARCH_GOAL_REJECTED"):
                    events_out.append({"event": deepcopy(ev), "call": deepcopy(item.get("call"))})
                    if ev.get("event") == "RESEARCH_GOAL_VERSION":
                        exported_cids.add(ev["payload"]["record"]["object_id"])

    need(bool(exported_cids), f"No versions found for source_thread_id={source_thread_id}")

    # Collect and strictly verify all inputs & origins referenced by exported versions.
    input_ids_ordered = []
    obs_ids = set()
    source_version_hashes = {}
    for item in events_out:
        ev = item["event"]
        if ev.get("event") != "RESEARCH_GOAL_VERSION":
            continue
        rec = ev["payload"]["record"]
        cid = rec["object_id"]
        source_version_hashes[cid] = digest(rec)
        m = rec.get("metadata") or {}
        for iid in [m.get("input_id")] + list(m.get("asserted_support_input_ids") or []):
            if isinstance(iid, str) and iid and iid not in input_ids_ordered:
                input_ids_ordered.append(iid)
        for oid in list(m.get("asserted_support_observation_ids") or []):
            if isinstance(oid, str) and oid:
                obs_ids.add(oid)

    inputs_out = []
    origins_out = {}
    primary_native = None
    for iid in input_ids_ordered:
        need(iid in store.inputs, f"Missing input record {iid}")
        inputs_out.append(deepcopy(store.inputs[iid]))
        resolved = _resolve_verified_origin(store, iid, native_fallback=native_fallback)
        origins_out[iid] = resolved
        if primary_native is None or resolved["bytes"] >= primary_native["bytes"]:
            primary_native = resolved
    need(primary_native is not None, "No verified native event log origin for exported inputs")

    observations_out = {oid: deepcopy(store.observations[oid]) for oid in sorted(obs_ids) if oid in store.observations}
    obs_bindings_out = {oid: deepcopy(store.observation_bindings[oid]) for oid in sorted(obs_ids) if oid in store.observation_bindings}
    for oid in sorted(obs_ids):
        if oid in store.origins:
            origins_out[oid] = deepcopy(store.origins[oid])

    # Evaluate lifecycle at end of Session A for deterministic per-item classification.
    lc_map = evaluate_lifecycle(store, source_thread_id, native_fallback=native_fallback)
    derived_shelved = derived_refine_shelved_topics(
        store, source_thread_id, native_fallback=native_fallback, verify_sources=True)
    constraints = session_constraint_clauses(
        store, source_thread_id, native_fallback=native_fallback, verify_sources=True)

    item_scopes = {}
    # 1. Active heads & standalone shelve heads (newest first for deterministic cap enforcement).
    raw_heads_desc = list(reversed(store.raw_heads(source_thread_id)))
    eligible_active_count = 0
    eligible_shelved_count = 0
    for rec in raw_heads_desc:
        cid = rec["object_id"]
        if cid not in exported_cids:
            continue
        meta = rec.get("metadata") or {}
        lc = lc_map.get(cid) or {}
        eff_status = lc.get("status", "source_unverified")
        hz = lc.get("horizon", "open")
        sources_ok = bool(lc.get("sources_verified"))
        inp_id = meta.get("input_id")
        src_lock_sha = origins_out[inp_id]["sha256"] if inp_id in origins_out else ""
        is_shelve_head = meta.get("sidecar_operation") == "shelve"
        icls = "shelved_head" if is_shelve_head else "active_head"
        hyp_text = str(((meta.get("hypothesis") or {}).get("hypothesis")) or "")
        quote_text = str(((meta.get("proposal") or {}).get("quote")) or "")
        shelve_text = str(meta.get("shelve_summary") or meta.get("shelved_topic") or "")
        raw_user_text = str((((store.inputs.get(inp_id) or {}).get("metadata") or {}).get("text")) or "")
        gov_text = _governing_user_sentences(
            raw_user_text,
            [shelve_text, quote_text, hyp_text] if is_shelve_head else [quote_text, hyp_text],
        )
        check_text = (
            f"{shelve_text}\n{hyp_text}\n{quote_text}\n{gov_text}"
            if is_shelve_head
            else f"{hyp_text}\n{quote_text}\n{gov_text}"
        )

        scope = "session_only"
        scope_reason = "default_fail_closed"
        if cid in session_only_set:
            scope_reason = "explicit_session_only_override"
        elif not sources_ok:
            scope_reason = "source_unverified"
        elif hz in ("turn", "artifact"):
            scope_reason = f"horizon_{hz}"
        elif CURRENT_SESSION_ONLY_RE.search(check_text):
            scope_reason = "current_session_only_marker"
        elif is_shelve_head:
            if eff_status != "shelved":
                scope_reason = f"non_surviving_status_{eff_status}"
            elif eligible_shelved_count >= MAX_CROSS_SESSION_SHELVED_HEADS:
                scope_reason = "cross_session_export_cap_exceeded"
            else:
                scope = "cross_session_eligible"
                scope_reason = "surviving_open_shelved_head"
                eligible_shelved_count += 1
        else:
            if eff_status != "active_candidate":
                scope_reason = f"non_surviving_status_{eff_status}"
            elif eligible_active_count >= MAX_CROSS_SESSION_ACTIVE_HEADS:
                scope_reason = "cross_session_export_cap_exceeded"
            else:
                scope = "cross_session_eligible"
                scope_reason = "surviving_open_active_head"
                eligible_active_count += 1

        item_scopes[cid] = {
            "item_id": cid,
            "item_class": icls,
            "transferable_scope": scope,
            "scope_reason": scope_reason,
            "source_thread_id": source_thread_id,
            "source_version_sha256": source_version_hashes[cid],
            "origin_input_id": inp_id,
            "source_lock_sha256": src_lock_sha,
            "export_lifecycle_status": eff_status,
            "horizon": hz,
        }

    # 2. Derived refine+shelved_topic tombstones (distinct item_id = f"{cid}:shelved").
    for ds in derived_shelved:
        sid = ds["candidate_id"]
        src_cid = ds["source_candidate_id"]
        if src_cid not in exported_cids:
            continue
        rec = store.versions[src_cid]
        meta = rec.get("metadata") or {}
        inp_id = meta.get("input_id")
        src_lock_sha = origins_out[inp_id]["sha256"] if inp_id in origins_out else ""
        cmeta = store.candidate_lifecycle_meta(src_cid)
        hz = cmeta["horizon"]
        topic = str(ds.get("shelved_topic") or "")
        raw_user_text = str((((store.inputs.get(inp_id) or {}).get("metadata") or {}).get("text")) or "")
        gov_shelf = _governing_user_sentences(raw_user_text, [topic])
        scope = "session_only"
        scope_reason = "default_fail_closed"
        if sid in session_only_set or src_cid in session_only_set:
            scope_reason = "explicit_session_only_override"
        elif hz in ("turn", "artifact"):
            scope_reason = f"horizon_{hz}"
        elif CURRENT_SESSION_ONLY_RE.search(f"{topic}\n{gov_shelf}"):
            scope_reason = "current_session_only_marker"
        elif eligible_shelved_count >= MAX_CROSS_SESSION_SHELVED_HEADS:
            scope_reason = "cross_session_export_cap_exceeded"
        else:
            scope = "cross_session_eligible"
            scope_reason = "surviving_open_derived_shelved"
            eligible_shelved_count += 1
        item_scopes[sid] = {
            "item_id": sid,
            "item_class": "shelved_head",
            "transferable_scope": scope,
            "scope_reason": scope_reason,
            "source_thread_id": source_thread_id,
            "source_version_sha256": source_version_hashes[src_cid],
            "origin_input_id": inp_id,
            "source_lock_sha256": src_lock_sha,
            "export_lifecycle_status": "shelved",
            "horizon": hz,
        }

    # 3. Atomic standing-constraint clauses (each clause independently classified).
    eligible_constraint_bytes = 0
    for c in constraints:
        cid_sc = c["constraint_id"]
        src_cid = c.get("source_candidate_id")
        if src_cid not in exported_cids:
            continue
        rec = store.versions[src_cid]
        meta = rec.get("metadata") or {}
        inp_id = meta.get("input_id")
        src_lock_sha = origins_out[inp_id]["sha256"] if inp_id in origins_out else ""
        cmeta = store.candidate_lifecycle_meta(src_cid)
        hz = cmeta["horizon"]
        ctext = str(c.get("text") or "")
        raw_user_text = str((((store.inputs.get(inp_id) or {}).get("metadata") or {}).get("text")) or "")
        gov_clause = _governing_user_sentences(raw_user_text, [ctext])
        cbytes = len(ctext.encode("utf-8"))
        scope = "session_only"
        scope_reason = "default_fail_closed"
        if cid_sc in session_only_set:
            scope_reason = "explicit_session_only_override"
        elif hz in ("turn", "artifact"):
            scope_reason = f"horizon_{hz}"
        elif cmeta.get("operator_status") == "withdrawn" or rec.get("status") == "withdrawn":
            scope_reason = "non_surviving_status_withdrawn"
        elif CURRENT_SESSION_ONLY_RE.search(f"{ctext}\n{gov_clause}"):
            scope_reason = "current_session_only_marker"
        elif cbytes > MAX_CROSS_SESSION_CONSTRAINT_CLAUSE_BYTES:
            scope_reason = "constraint_clause_exceeds_240b"
        elif eligible_constraint_bytes + cbytes > MAX_CROSS_SESSION_CONSTRAINTS_TOTAL_BYTES:
            scope_reason = "cross_session_export_cap_exceeded"
        else:
            scope = "cross_session_eligible"
            scope_reason = "surviving_open_standing_constraint"
            eligible_constraint_bytes += cbytes
        item_scopes[cid_sc] = {
            "item_id": cid_sc,
            "item_class": "standing_constraint_clause",
            "transferable_scope": scope,
            "scope_reason": scope_reason,
            "source_thread_id": source_thread_id,
            "source_version_sha256": source_version_hashes[src_cid],
            "origin_input_id": inp_id,
            "source_lock_sha256": src_lock_sha,
            "export_lifecycle_status": "active_constraint",
            "horizon": hz,
        }

    bundle_id = f"csb-{uuid.uuid4().hex}"
    registry_dir = (store.root.parent / "cross-session-bundles").resolve()
    registry_dir.mkdir(parents=True, exist_ok=True)
    exported_at = time.time()
    source_journal_sha = sha(store.path)

    bundle = {
        "schema": CROSS_SESSION_BUNDLE_SCHEMA,
        "bundle_version": 1,
        "bundle_id": bundle_id,
        "export_registry_dir": str(registry_dir),
        "source_thread_id": source_thread_id,
        "expected_target_thread_id": expected_target_thread_id,
        "source_journal_sha256": source_journal_sha,
        "source_native_events_path": primary_native["path"],
        "source_native_events_bytes": primary_native["bytes"],
        "source_native_events_sha256": primary_native["sha256"],
        "inputs": inputs_out,
        "observations": observations_out,
        "observation_bindings": obs_bindings_out,
        "origins": origins_out,
        "events": events_out,
        "source_version_hashes": source_version_hashes,
        "item_scopes": item_scopes,
        "active_goal_adoption_disabled": True,
        "goal_is_not_authorization": True,
        "exported_at_utc": exported_at,
    }
    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_p.with_suffix(out_p.suffix + ".tmp")
    raw = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    tfd = os.open(str(tmp), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        _write_all_and_fsync(tfd, raw)
    finally:
        os.close(tfd)
    tmp.replace(out_p)
    _fsync_dir(out_p.parent)
    exported_file_sha = hashlib.sha256(raw).hexdigest()
    exported_file_bytes = len(raw)

    # Record authoritative export handoff digest under Session A's journal parent directory.
    export_rec_path = registry_dir / f"{bundle_id}.export.json"
    export_rec = {
        "schema": CROSS_SESSION_EXPORT_SCHEMA,
        "bundle_id": bundle_id,
        "source_thread_id": source_thread_id,
        "source_journal_path": str(store.path.resolve()),
        "source_journal_sha256": source_journal_sha,
        "exported_bundle_path": str(out_p.resolve()),
        "exported_bundle_file_sha256": exported_file_sha,
        "exported_bundle_bytes": exported_file_bytes,
        "expected_target_thread_id": expected_target_thread_id,
        "exported_at_utc": exported_at,
    }
    raw_export_rec = json.dumps(export_rec, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    efd = os.open(str(export_rec_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        _write_all_and_fsync(efd, raw_export_rec)
    finally:
        os.close(efd)
    _fsync_dir(registry_dir)
    need(export_rec_path.read_bytes() == raw_export_rec, "Export registry read-back verification failed")

    return {
        "bundle_id": bundle_id,
        "export_registry_dir": str(registry_dir),
        "export_record_path": str(export_rec_path),
        "bundle_path": str(out_p.resolve()),
        "bundle_sha256": exported_file_sha,
        "bundle_bytes": exported_file_bytes,
        "source_thread_id": source_thread_id,
        "expected_target_thread_id": expected_target_thread_id,
        "item_scope_summary": {
            k: {"item_class": v["item_class"], "transferable_scope": v["transferable_scope"],
                "scope_reason": v["scope_reason"]}
            for k, v in item_scopes.items()
        },
    }


def import_cross_session_bundle(
    store: ContinuityJournal,
    bundle_path,
    *,
    target_thread_id: str,
) -> bool:
    """Import a verified cross-session Goal bundle bound strictly to ONE target_thread_id.

    Verifies export-time raw file SHA-256 against Session A's authoritative export registry,
    atomically claims single-target binding in <export_registry_dir>/<bundle_id>.binding.json
    (shared across all byte-identical copies) with full write-all + fsync + read-back verification
    BEFORE writing any Journal entry.
    """
    store.reload()
    need(isinstance(target_thread_id, str) and bool(target_thread_id.strip()),
         "target_thread_id must be a non-empty string")
    bp = Path(bundle_path)
    need(bp.is_file(), f"Cross-session bundle not found: {bp}")
    raw_bundle_bytes = bp.read_bytes()
    bundle_sha = hashlib.sha256(raw_bundle_bytes).hexdigest()
    try:
        bundle = json.loads(raw_bundle_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Malformed cross-session bundle: {exc}") from exc
    need(isinstance(bundle, dict) and bundle.get("schema") == CROSS_SESSION_BUNDLE_SCHEMA
         and bundle.get("bundle_version") == 1,
         "Unsupported cross-session bundle schema/version")
    source_thread_id = bundle.get("source_thread_id")
    need(isinstance(source_thread_id, str) and bool(source_thread_id), "Bundle missing source_thread_id")
    need(target_thread_id != source_thread_id, "Cross-session import target_thread_id cannot equal source_thread_id")
    exp_target = bundle.get("expected_target_thread_id")
    if exp_target is not None:
        need(exp_target == target_thread_id,
             f"Bundle expected_target_thread_id={exp_target!r} != target_thread_id={target_thread_id!r}")

    # Verify authoritative export-time raw file digest BEFORE any binding claim or journal write.
    bundle_id = bundle.get("bundle_id")
    raw_reg_dir = bundle.get("export_registry_dir")
    need(isinstance(bundle_id, str) and bool(_SAFE_BUNDLE_ID_RE.match(bundle_id)),
         "Bundle missing valid bundle_id")
    need(isinstance(raw_reg_dir, str) and bool(raw_reg_dir),
         "Bundle missing export_registry_dir")
    reg_dir = Path(raw_reg_dir).resolve()
    need(reg_dir.is_dir(), f"Authoritative export_registry_dir missing: {reg_dir}")
    export_rec_path = reg_dir / f"{bundle_id}.export.json"
    need(export_rec_path.is_file(), f"Authoritative export handoff record missing: {export_rec_path}")
    try:
        export_rec = json.loads(export_rec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Malformed authoritative export handoff record: {exc}") from exc
    need(isinstance(export_rec, dict)
         and export_rec.get("schema") == CROSS_SESSION_EXPORT_SCHEMA
         and export_rec.get("bundle_id") == bundle_id
         and export_rec.get("source_thread_id") == source_thread_id
         and export_rec.get("source_journal_sha256") == bundle.get("source_journal_sha256")
         and export_rec.get("expected_target_thread_id") == exp_target,
         "Authoritative export handoff metadata mismatch")
    src_jpath = export_rec.get("source_journal_path")
    need(isinstance(src_jpath, str) and Path(src_jpath).is_file()
         and Path(src_jpath).resolve().parent.parent == reg_dir.parent,
         "Authoritative export registry path does not match Session A journal root")
    need(export_rec.get("exported_bundle_file_sha256") == bundle_sha
         and export_rec.get("exported_bundle_bytes") == len(raw_bundle_bytes),
         "Bundle raw file SHA-256/bytes differ from authoritative export handoff digest")

    # Reject any global scope binding embedded anywhere in the bundle.
    raw_bindings = bundle.get("bindings")
    if isinstance(raw_bindings, dict):
        for b in raw_bindings.values():
            need(isinstance(b, dict) and b.get("kind") != "global",
                 "Global binding is forbidden in cross-session bundles")
    need(bundle.get("scope_kind") != "global" and bundle.get("binding_kind") != "global",
         "Global binding is forbidden in cross-session bundles")

    # Verify Session A's primary native log prefix on disk BEFORE importing (fail-closed).
    sn_path = bundle.get("source_native_events_path")
    sn_bytes = bundle.get("source_native_events_bytes")
    sn_sha = bundle.get("source_native_events_sha256")
    need(isinstance(sn_path, str) and bool(sn_path)
         and type(sn_bytes) is int and sn_bytes > 0
         and isinstance(sn_sha, str) and len(sn_sha) == 64,
         "Bundle missing source_native_events lock")
    need(Path(sn_path).is_file(), "Session A native events log missing")
    sn_raw = Path(sn_path).read_bytes()
    sn_prefix = sn_raw[:sn_bytes]
    need(len(sn_prefix) == sn_bytes and hashlib.sha256(sn_prefix).hexdigest() == sn_sha,
         "Session A native events prefix mismatch")

    events = bundle.get("events")
    inputs = bundle.get("inputs")
    origins = bundle.get("origins")
    version_hashes = bundle.get("source_version_hashes")
    raw_item_scopes = bundle.get("item_scopes")
    need(isinstance(events, list) and bool(events)
         and isinstance(inputs, list) and bool(inputs)
         and isinstance(origins, dict) and bool(origins)
         and isinstance(version_hashes, dict) and bool(version_hashes)
         and isinstance(raw_item_scopes, dict),
         "Cross-session bundle missing required collections")

    # Verify every input's Session A native origin prefix proves the input text.
    inputs_by_id = {}
    stamped_origins = {}
    for inp in inputs:
        iid = inp.get("object_id")
        need(isinstance(iid, str) and iid in origins, f"Bundle input origin missing: {iid}")
        inputs_by_id[iid] = inp
        orig = origins[iid]
        need(isinstance(orig, dict) and isinstance(orig.get("path"), str)
             and type(orig.get("bytes")) is int and orig["bytes"] > 0
             and isinstance(orig.get("sha256"), str) and len(orig["sha256"]) == 64,
             f"Malformed input origin for {iid}")
        op = Path(orig["path"])
        need(op.is_file(), f"Session A native log missing for {iid}")
        oraw = op.read_bytes()
        oprefix = oraw[:orig["bytes"]]
        need(len(oprefix) == orig["bytes"]
             and hashlib.sha256(oprefix).hexdigest() == orig["sha256"]
             and ContinuityJournal._prefix_proves_input(oprefix, inp),
             f"Session A native prefix verification failed for {iid}")
        stamped_origins[iid] = {
            "path": str(op.resolve()),
            "bytes": int(orig["bytes"]),
            "sha256": str(orig["sha256"]),
            "origin_thread": source_thread_id,
            "imported_cross_session": True,
        }
    for oid, orig in origins.items():
        if oid not in stamped_origins:
            stamped_origins[oid] = {**deepcopy(orig), "origin_thread": source_thread_id, "imported_cross_session": True}

    # Verify every version record hash & collect roots.
    roots = {}
    verified_cids = set()
    for item in events:
        ev = item.get("event") if isinstance(item, dict) else None
        need(isinstance(ev, dict) and ev.get("thread_id") == source_thread_id,
             "Bundle event thread_id mismatch")
        if ev.get("event") == "RESEARCH_GOAL_VERSION":
            rec = ev["payload"]["record"]
            cid = rec["object_id"]
            need(cid in version_hashes and digest(rec) == version_hashes[cid],
                 f"Bundle version hash mismatch for {cid}")
            verified_cids.add(cid)
            if rec["metadata"]["previous_candidate_id"] is None:
                roots[cid] = {
                    "kind": "target_thread",
                    "origin_thread": source_thread_id,
                    "target_thread_id": target_thread_id,
                    "basis": "explicit_cross_session_bundle_import",
                }
    need(bool(verified_cids) and bool(roots), "Bundle contains no valid version roots")

    # Stamp target_thread_id onto every item_scope (fail-closed on unknown transferable_scope).
    stamped_scopes = {}
    for iid, sc in raw_item_scopes.items():
        need(isinstance(sc, dict) and sc.get("item_id") == iid
             and sc.get("item_class") in CROSS_SESSION_ITEM_CLASSES
             and sc.get("source_thread_id") == source_thread_id,
             f"Malformed item_scope for {iid}")
        tscope = sc.get("transferable_scope")
        if tscope not in TRANSFERABLE_SCOPES:
            tscope = "session_only"
        sv_sha = sc.get("source_version_sha256")
        need(isinstance(sv_sha, str) and len(sv_sha) == 64 and sv_sha in version_hashes.values(),
             f"item_scope source_version_sha256 mismatch for {iid}")
        stamped_scopes[iid] = {
            **deepcopy(sc),
            "transferable_scope": tscope,
            "target_thread_id": target_thread_id,
        }

    payload = {
        "schema": CROSS_SESSION_BUNDLE_SCHEMA,
        "bundle_sha256": bundle_sha,
        "source_thread_id": source_thread_id,
        "target_thread_id": target_thread_id,
        "source_native_events_path": str(Path(sn_path).resolve()),
        "source_native_events_bytes": sn_bytes,
        "source_native_events_sha256": sn_sha,
        "inputs": deepcopy(inputs),
        "observations": deepcopy(bundle.get("observations") or {}),
        "observation_bindings": deepcopy(bundle.get("observation_bindings") or {}),
        "origins": stamped_origins,
        "events": deepcopy(events),
        "bindings": roots,
        "item_scopes": stamped_scopes,
        "import_is_not_new_model_behavior": True,
        "changes_tool_authorization": False,
        "active_goal_changed": False,
        "is_Goal_or_authority": False,
    }

    cs_key = (bundle_sha, target_thread_id)
    already_in_store = cs_key in store.cross_session_imports
    if already_in_store:
        need(store.cross_session_imports[cs_key] == payload,
             "Same cross-session import identity changed bindings/content")
    else:
        need(not store.cross_session_imports and not store.imports and not store.versions,
             "Cross-session bundle must import into a fresh empty ContinuityJournal")

    # Atomically claim or verify single authoritative target binding under Session A's
    # export_registry_dir (<export_registry_dir>/<bundle_id>.binding.json) so original AND every
    # byte-identical copy contend on ONE exclusive claim. Uses full write-all + fsync + immediate
    # read-back verification BEFORE any Journal write; on short write / OSError / read-back error,
    # aborts BEFORE any Journal write leaving the corrupt placeholder intact so retries fail closed.
    binding_path = reg_dir / f"{bundle_id}.binding.json"
    claim_obj = {
        "schema": CROSS_SESSION_BINDING_SCHEMA,
        "bundle_id": bundle_id,
        "bundle_path": str(bp.resolve()),
        "bundle_sha256": bundle_sha,
        "source_thread_id": source_thread_id,
        "claimed_target_thread_id": target_thread_id,
        "claimed_at_utc": time.time(),
    }
    raw_claim = json.dumps(claim_obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(str(binding_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            _write_all_and_fsync(fd, raw_claim)
        finally:
            os.close(fd)
        _fsync_dir(reg_dir)
        rb_raw = binding_path.read_bytes()
        need(len(rb_raw) == len(raw_claim) and rb_raw == raw_claim,
             f"Cross-session binding read-back byte mismatch ({len(rb_raw)}/{len(raw_claim)} B)")
        rb_claim = json.loads(rb_raw.decode("utf-8"))
        need(isinstance(rb_claim, dict)
             and rb_claim.get("schema") == CROSS_SESSION_BINDING_SCHEMA
             and rb_claim.get("bundle_id") == bundle_id
             and rb_claim.get("bundle_sha256") == bundle_sha
             and rb_claim.get("source_thread_id") == source_thread_id
             and rb_claim.get("claimed_target_thread_id") == target_thread_id,
             "Cross-session binding read-back integrity mismatch")
    except FileExistsError:
        try:
            existing_raw = binding_path.read_bytes()
            existing_claim = json.loads(existing_raw.decode("utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Malformed/corrupt cross-session bundle binding record: {binding_path}") from exc
        need(isinstance(existing_claim, dict)
             and existing_claim.get("schema") == CROSS_SESSION_BINDING_SCHEMA
             and existing_claim.get("bundle_id") == bundle_id
             and existing_claim.get("source_thread_id") == source_thread_id,
             f"Invalid cross-session bundle binding record: {binding_path}")
        need(existing_claim.get("bundle_sha256") == bundle_sha,
             "Cross-session bundle bytes changed after target-thread binding claim")
        need(existing_claim.get("claimed_target_thread_id") == target_thread_id,
             f"Cross-session bundle already bound to target_thread_id={existing_claim.get('claimed_target_thread_id')!r}; cannot bind {target_thread_id!r}")
        if not already_in_store:
            # Re-verify durability of BOTH the existing binding file AND its parent directory
            # before allowing first Journal append (blocks EIO bypass on retry).
            _fsync_file(binding_path)
            _fsync_dir(reg_dir)

    if already_in_store:
        return False
    store.append("CROSS_SESSION_IMPORT", payload)
    return True

def import_bundle(store, bundle_path, *, global_families=()):
    """Import only a previously audited evidence-closed bundle; recheck its raw records."""
    bundle_path = Path(bundle_path)
    bundle = json.loads(bundle_path.read_text())
    locks = bundle.get("all_source_hashes", {str(Path(bundle["source_root"])/k): v
                                            for k, v in bundle["source_hashes"].items()})
    need(locks and all(Path(k).is_file() and sha(k) == v for k, v in locks.items()),
         "Import original history missing/changed")
    native = []; journals = []
    roots = bundle.get("history_roots", [bundle["source_root"]])
    for root in roots:
        native += lines(Path(root)/"app-server-events.jsonl")
        journals += lines(Path(root)/"goal-events.jsonl")
    calls = {}
    raw_call_threads = {}
    for row in native:
        m = row.get("message", {})
        if m.get("method") == "item/tool/call":
            call = m["params"]; key = call["callId"]
            need(key not in calls or calls[key] == call, "Native Call ID conflict")
            calls[key] = call
        elif m.get("method") == "rawResponseItem/completed":
            par = m.get("params") or {}; it = par.get("item") or {}
            if it.get("type") == "function_call" and it.get("call_id"):
                raw_call_threads[it["call_id"]] = par.get("threadId")
    trajectory = []
    for path in locks:
        if Path(path).name == "execution-contract.trajectory.jsonl":
            trajectory += lines(path)
    observations = verified_observations(trajectory, native,
        bundle["snapshot"]["workflow_continuity"]["attempts"],
        inputs=bundle["inputs"])
    need(observations == bundle["observations"], "Bundle Observation differs from raw execution history")
    observation_bindings = {}
    for st in bundle["snapshot"]["workflow_continuity"]["attempts"]:
        oid = st["execution_observation_id"]
        if oid:
            h = st["action"]["harness"]
            if oid.startswith("harness-event:") and "execution_contract" not in st["action"]:
                observation_bindings[oid] = {"call_id": h["call_id"], "turn_id": h["turn_id"],
                    "thread_id": raw_call_threads[h["call_id"]], "workflow_id": st["workflow_id"],
                    "input_id": h["input_id"], "decision": {
                        "kind": "codex_router_rejection", "allowed": False,
                        "tool": st.get("tool"), "capability": st.get("capability"),
                        "event_id": oid[len("harness-event:"):]}}
            else:
                observation_bindings[oid] = {"call_id": h["call_id"], "turn_id": h["turn_id"],
                    "thread_id": calls[h["call_id"]]["threadId"], "workflow_id": st["workflow_id"],
                    "input_id": h["input_id"], "decision": st["action"]["execution_contract"]}
    need(observation_bindings == bundle.get("observation_bindings", observation_bindings), "Bundle Observation provenance differs")
    origins = {}
    for record in bundle["inputs"]:
        m = record["metadata"]; matches = []
        for root in roots:
            p = Path(root)/"app-server-events.jsonl"
            for row in lines(p):
                msg = row.get("message", {}); it = msg.get("params", {}).get("item", {})
                if msg.get("method") == "item/completed" and it.get("type") == "userMessage":
                    par = msg["params"]; text = "".join(c.get("text", "") for c in it["content"] if c.get("type") == "text")
                    if par["turnId"] == m["provenance"]["turn_id"] and par["threadId"] == m["provenance"]["thread_id"] and text == m["text"]:
                        matches.append(p)
        need(matches, "Original input absent from Native record")
        p = matches[0]; origins[record["object_id"]] = {"path": str(p), "bytes": p.stat().st_size, "sha256": sha(p)}
    for path in locks:
        if Path(path).name == "execution-contract.trajectory.jsonl":
            for row in lines(path):
                if row["event_type"] == "OBSERVATION":
                    oid = row["payload"]["execution_observation"]["observation_id"]
                    origins[oid] = {"path": path, "bytes": Path(path).stat().st_size, "sha256": sha(path)}
    for oid in observations:
        if oid not in origins and oid.startswith("harness-event:"):
            event_id = oid[len("harness-event:"):]
            for root in roots:
                p = Path(root)/"app-server-events.jsonl"
                if any((r.get("message", {}).get("method") == "rawResponseItem/completed"
                        and (r.get("message", {}).get("params") or {}).get("item", {}).get("type") == "function_call_output"
                        and (r.get("message", {}).get("params") or {}).get("item", {}).get("id") == event_id)
                       for r in lines(p)):
                    origins[oid] = {"path": str(p), "bytes": p.stat().st_size, "sha256": sha(p)}
                    break
    events = []; seen = {}
    for event in journals:
        if event["event"] not in ("RESEARCH_GOAL_VERSION", "RESEARCH_GOAL_REJECTED"): continue
        p = event["payload"]; key = (event["event"], event["thread_id"], p["turn_id"], p["call_id"])
        if key in seen:
            need(seen[key] == event, "Conflicting duplicate historical Goal event")
            continue
        seen[key] = event; call = calls.get(p["call_id"])
        if event["event"] == "RESEARCH_GOAL_VERSION":
            need(p["record"] in bundle["versions"], "Bundle missing recorded version")
            completed = [x["message"]["params"]["item"] for x in native
                         if x.get("message", {}).get("method") == "item/completed"
                         and x["message"]["params"].get("item", {}).get("id") == p["call_id"]]
            need(completed, "Native accepted receipt missing")
            receipt = json.loads(completed[-1]["contentItems"][0]["text"])
            need(all(receipt.get(k) == p["receipt"][k] for k in
                     ("candidate_id","operation","committed","candidate_sha256","payload_sha256","ok")),
                 "Journal/Native receipt mismatch")
        events.append({"event": event, "call": call})
    need([x["event"]["payload"]["record"] for x in events
          if x["event"]["event"] == "RESEARCH_GOAL_VERSION"] == bundle["versions"],
         "Bundle contains versions not in original commit journal")
    roots_set = {r["object_id"] for r in bundle["versions"] if r["metadata"]["previous_candidate_id"] is None}
    need(set(global_families) <= roots_set, "Global scope must name explicit original family roots")
    bindings = {r["object_id"]: {"kind": "global" if r["object_id"] in global_families else "local",
        "origin_thread": r["metadata"]["thread_id"], "basis": "explicit research operator binding, not adoption or model inference"}
        for r in bundle["versions"] if r["object_id"] in roots_set}
    payload = {"bundle_sha256": sha(bundle_path), "inputs": bundle["inputs"],
               "observations": bundle["observations"], "observation_bindings": observation_bindings,
               "events": events,
               "origins": origins, "bindings": bindings, "import_is_not_new_model_behavior": True}
    if payload["bundle_sha256"] in store.imports:
        old = next(x["payload"] for x in store.entries if x["kind"] == "IMPORT"
                   and x["payload"]["bundle_sha256"] == payload["bundle_sha256"])
        need(old == payload, "Same import identity changed bindings/content")
        return False
    need(not store.imports and not store.versions, "Use one verified bootstrap; do not merge unrelated histories")
    store.append("IMPORT", payload)
    need(list(store.versions.values()) == bundle["versions"], "Imported version order differs")
    return True

class PersistentGoals(GoalResearch):
    """Research adapter; Native origin identities stay immutable across Threads."""
    def __init__(self, semantic, path, store, *, projection_policy=None, prior_entry_outcome=None):
        super().__init__(semantic, path)
        self.store = store; self.native_call = None
        self.handled = deepcopy(store.handled)
        self.projection_policy = projection_policy
        self.prior_entry_outcome = prior_entry_outcome
        self.last_projection_eval = None

    def records(self, state):
        return [RuntimeObjectRecord(**r) for r in self.store.visible(state.thread_id)]

    def original_inputs(self, state):
        current = super().original_inputs(state)
        ids = {x.object_id for x in current}
        visible = self.store.visible(state.thread_id)
        required = {i for r in visible for i in [r["metadata"]["input_id"]] + r["metadata"]["asserted_support_input_ids"]}
        return [RuntimeObjectRecord(**deepcopy(self.store.inputs[i])) for i in required if i not in ids] + current

    def _new_inputs(self, records):
        new = []
        for item in records:
            current = item.to_dict()
            saved = self.store.inputs.get(item.object_id)
            if saved is None:
                new.append(current)
                continue
            if saved == current:
                continue
            # The Harness appends event witnesses as the Turn progresses. The
            # Journal retains its first verified snapshot and its original origin.
            original_ids = saved["source_event_ids"]
            ids = current["source_event_ids"]
            need(isinstance(ids, list) and isinstance(original_ids, list)
                 and ids[:len(original_ids)] == original_ids
                 and all(isinstance(i, str) and i for i in ids)
                 and len(ids) == len(set(ids))
                 and {**current, "source_event_ids": original_ids} == saved,
                 "Input identity reused")
        return new

    def _event(self, thread_id, event, payload):
        row = {"schema": "uaea.goal_integration.v1", "event": event, "thread_id": thread_id,
               "mode": "shadow", "projection": "optional", "payload": deepcopy(payload),
               "changes_tool_authorization": False, "completes_workflow": False, "writes_memory": False}
        state = self._state(thread_id)
        records = super().original_inputs(state)
        inputs = self._new_inputs(records)
        native_path = self.path.with_name("app-server-events.jsonl")
        native_rows = lines(native_path) if native_path.exists() else []
        origins = {}
        if inputs:
            if native_path.exists():
                native_user_msgs = _native_user_messages(native_rows)
                for r in inputs:
                    m = r.get("metadata") or {}
                    prov = m.get("provenance") or {}
                    need((prov.get("thread_id"), prov.get("turn_id"), m.get("text")) in native_user_msgs,
                         "Original input absent from Native record")
                    origins[r["object_id"]] = {"path": str(native_path), "bytes": native_path.stat().st_size, "sha256": sha(native_path)}
        all_observations = {}
        p = self.path.with_name("execution-contract.trajectory.jsonl")
        step_dicts = [x.to_dict() for x in state.runtime_objects.step_runs]
        has_step_obs = any(x.get("execution_observation_id") for x in step_dicts)
        known_inputs = {**self.store.inputs, **{r["object_id"]: r for r in inputs}}
        if p.exists() or has_step_obs:
            all_observations = verified_observations(
                lines(p) if p.exists() else [],
                native_rows,
                step_dicts,
                inputs=known_inputs,
            )
        observations = {
            oid: obs for oid, obs in all_observations.items()
            if oid not in self.store.observations or self.store.observations[oid] != obs
        }
        bindings = {}
        for st, st_dict in zip(state.runtime_objects.step_runs, step_dicts):
            oid = st.execution_observation_id
            if oid in all_observations:
                h = st.action["harness"]
                if oid.startswith("harness-event:") and "execution_contract" not in st.action:
                    obs_thread = (all_observations[oid].get("data") or {}).get("thread_id")
                    need(obs_thread == thread_id, "Router-rejected observation thread mismatch")
                    binding = {"call_id": h["call_id"], "turn_id": h["turn_id"],
                        "thread_id": thread_id, "workflow_id": st.workflow_id, "input_id": h["input_id"],
                        "decision": {
                            "kind": "codex_router_rejection", "allowed": False,
                            "tool": st_dict.get("tool"), "capability": st_dict.get("capability"),
                            "event_id": oid[len("harness-event:"):]}}
                    origin_path = native_path
                else:
                    binding = {"call_id": h["call_id"], "turn_id": h["turn_id"],
                        "thread_id": thread_id, "workflow_id": st.workflow_id, "input_id": h["input_id"],
                        "decision": deepcopy(st.action["execution_contract"])}
                    origin_path = p
                if oid not in self.store.observation_bindings or self.store.observation_bindings[oid] != binding:
                    bindings[oid] = binding
                if oid in observations or oid in bindings or oid not in self.store.origins:
                    origins[oid] = {"path": str(origin_path), "bytes": origin_path.stat().st_size, "sha256": sha(origin_path)}
        self.store.append("EVENT", {"event": row, "call": deepcopy(self.native_call),
                    "inputs": inputs, "observations": observations,
                    "observation_bindings": bindings, "origins": origins})
        return row

    def save(self, thread_id):
        # Derived output only; never loaded as recovery authority.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        value = {"derived_from": str(self.store.path), "journal_sha256": sha(self.store.path),
                 "heads": self.store.heads(thread_id), "versions": self.store.visible(thread_id),
                 "active_goal_id": "", "not_recovery_authority": True}
        path = self.path.with_name("goal-research-state.json"); tmp = path.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(value, f, ensure_ascii=False, indent=2); f.flush(); os.fsync(f.fileno())
        tmp.replace(path)

    def context(self, thread_id):
        # Reuse existing authority envelope. Only the research hypothesis view is persistent.
        from research.goal_hypothesis import DESCRIPTION, TOOL
        if self.projection_policy is not None:
            view_obj, eval_info = self.store.guarded_view(
                thread_id,
                policy=self.projection_policy,
                prior_entry_outcome=self.prior_entry_outcome,
                native_fallback=self.path.with_name("app-server-events.jsonl"),
            )
            self.last_projection_eval = eval_info
        else:
            view_obj = self.store.view(thread_id)
        return {"uaea.goal_state": {"kind": "application", "value": json.dumps({
            "schema": "uaea.goal_integration.v1", "mode": "shadow",
            "state_sha256": digest(self._goal_state(self._state(thread_id))),
            "active_goal_id": "", "decision_id": None,
            "goal_completion_established": False, "goal_is_not_authorization": True,
            "research_channel": TOOL, "instruction": DESCRIPTION}, ensure_ascii=False)},
            "uaea.goal_hypotheses": {"kind": "untrusted",
                "value": json.dumps(view_obj, ensure_ascii=False)}}

"""Translate only the text + Host function subset used by this isolated Harness."""
import json
import sqlite3
import uuid

from .billing import MODEL, Refused, cost

ALLOWED = {"read_section", "goal_hypothesis"}
MIN_SECTION_INDEX = 1


def wire(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def ident(prefix):
    return prefix + uuid.uuid4().hex


def response_struct(raw):
    """Expose object receipts as Struct; preserve all other Host values verbatim."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.lstrip().startswith("{"):
        try:
            value = json.loads(raw)
        except ValueError:
            pass
        else:
            if isinstance(value, dict):
                return value
    return {"output": raw}


def function_declaration(tool):
    schema = tool["parameters"]
    if tool["name"] == "read_section":
        # 0.170 normalizes away numeric bounds on dynamic tools before Bridge sees them.
        # Restore only the known ordinal bound, on the outbound copy of this Host tool.
        props = schema.get("properties", {})
        ordinal = props.get("section_index", {})
        if ordinal.get("type") == "integer" and "minimum" not in ordinal:
            schema = {**schema, "properties": {**props, "section_index": {**ordinal, "minimum": MIN_SECTION_INDEX}}}
    return {"name": tool["name"], "description": tool.get("description", ""), "parametersJsonSchema": schema}


def function_policy(choice, names):
    if choice == "auto":
        return {"mode": "AUTO"}
    if choice == "none":
        return {"mode": "NONE"}
    if (isinstance(choice, dict) and choice.get("type") == "function"
            and isinstance(choice.get("name"), str) and choice["name"] in names):
        return {"mode": "ANY", "allowedFunctionNames": [choice["name"]]}
    raise Refused("Unsupported tool_choice or function not advertised by this Host")


def message_text(item):
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not all(
            p.get("type") in ("input_text", "output_text", "text") and isinstance(p.get("text"), str)
            for p in content):
        raise Refused("Only literal text messages are supported")
    return "".join(p["text"] for p in content)


class History:
    """Private to one backend/model/session. Restore exact native Parts, including empty signed Parts."""
    def __init__(self, path):
        self.path = path
        self.execute("CREATE TABLE IF NOT EXISTS groups (id TEXT PRIMARY KEY, parts TEXT, items TEXT)")
        self.execute("CREATE TABLE IF NOT EXISTS summaries (id TEXT PRIMARY KEY, body TEXT)")

    def execute(self, sql, args=()):
        db = sqlite3.connect(self.path)
        try:
            with db:
                return db.execute(sql, args).fetchall()
        finally:
            db.close()

    def save(self, rid, parts, items):
        self.execute("INSERT INTO groups VALUES(?,?,?)", (rid, wire(parts), wire(items)))

    def compact(self, text):
        key = ident("gem_compact_")
        self.execute("INSERT INTO summaries VALUES(?,?)", (key,text))
        return {"type":"compaction", "encrypted_content":key}

    def native(self, request, cap, compact=False):
        if request.get("model") != MODEL or request.get("previous_response_id"):
            raise Refused("Unsupported model or implicit external history")
        groups = [(json.loads(p),json.loads(i)) for p,i in self.execute("SELECT parts,items FROM groups")]
        instructions = request.get("instructions") or ""
        source = request.get("input")
        if isinstance(source,str):
            source = [{"role":"user","content":source}]
        if not isinstance(source,list):
            raise Refused("Expected explicit history")
        source = [i for i in source if i.get("type") != "reasoning"]
        contents = []
        def append(role, parts):
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role":role,"parts":list(parts)})
        i = 0
        while i < len(source):
            item = source[i]
            kind, role = item.get("type","message"), item.get("role")
            if kind == "compaction":
                rows = self.execute("SELECT body FROM summaries WHERE id=?", (item.get("encrypted_content"),))
                if not rows:
                    raise Refused("Unknown compaction identity")
                append("user", [{"text":rows[0][0]}])
            elif kind == "message" and role in ("developer","system","user"):
                # Historical developer messages remain at their position; the newest is not a new user grant.
                t = message_text(item)
                if role == "user":
                    append("user",[{"text":t}])
                else:
                    ref=f"{role} item {i}"
                    instructions += "\n[" + ref + "]\n" + t
                    append("user",[{"text":"[" + ref + "]"}])
            elif kind == "function_call" or (kind == "message" and role=="assistant"):
                def matches(want, got):
                    if want["type"] != got.get("type","message"):
                        return False
                    if want["type"] == "function_call":
                        return (want["name"] == got.get("name") and want["call_id"] == got.get("call_id")
                                and json.loads(want["arguments"]) == json.loads(got["arguments"]))
                    return (got.get("role") == "assistant" and message_text(want) == message_text(got)
                            and (not got.get("id") or want["id"] == got["id"]))
                found = [(parts,items) for parts,items in groups if items and i+len(items)<=len(source)
                         and all(matches(w,g) for w,g in zip(items,source[i:i+len(items)]))]
                if len(found)!=1:
                    raise Refused("Missing or ambiguous native signed history")
                parts,items = found[0]
                append("model",parts)
                i += len(items)
                calls = [w for w in items if w["type"]=="function_call"]
                results = source[i:i+len(calls)]
                by_id = {r.get("call_id"):r for r in results}
                if len(results)!=len(calls) or set(by_id)!={w["call_id"] for w in calls}:
                    raise Refused("Incomplete parallel Host receipts")
                fc = [p["functionCall"] for p in parts if "functionCall" in p]
                for call,native in zip(calls,fc):
                    result = by_id[call["call_id"]]
                    if result.get("type")!="function_call_output":
                        raise Refused("Invalid Host receipt")
                    response = {"name":call["name"],"response":response_struct(result["output"])}
                    if native.get("id"):
                        response["id"] = native["id"]
                    append("user",[{"functionResponse":response}])
                i += len(results)
                continue
            else:
                raise Refused("Unbound tool output or unsupported history item")
            i += 1
        declarations = []
        for t in request.get("tools",[]):
            if t.get("type")=="function" and t.get("name") in ALLOWED:
                declarations.append(function_declaration(t))
        requested = request.get("max_output_tokens") or cap
        if type(requested) is not int or requested<=0:
            raise Refused("Invalid output limit")
        body = {"contents":contents,"generationConfig":{"maxOutputTokens":min(cap,requested),
                "thinkingConfig":{"includeThoughts":True,"thinkingLevel":"low"}}}
        if compact:
            instructions += "\nSummarize the conversation for handoff. Preserve source limitations and unfinished work."
        else:
            if declarations:
                body["tools"] = [{"functionDeclarations":declarations}]
            if declarations or "tool_choice" in request:
                policy = function_policy(request.get("tool_choice", "auto"), {d["name"] for d in declarations})
                body["toolConfig"] = {"functionCallingConfig": policy}
        if instructions:
            body["systemInstruction"] = {"parts":[{"text":instructions}]}
        return body


class Stream:
    def __init__(self, send, allowed, *, require_call=False):
        self.rid, self.mid = ident("resp_gem_"),ident("msg_")
        self.parts, self.items, self.text = [], [], ""
        self.send, self.allowed, self.seq = send, allowed, 0
        self.require_call = require_call
        self.finish_reason = self.usage = None
        self.thought = ""
        self.has_reasoning = False
        self.event("response.created",response={"id":self.rid,"status":"in_progress"})

    def event(self, kind, **fields):
        self.send(dict(type=kind,sequence_number=self.seq,**fields))
        self.seq += 1

    def chunk(self, obj):
        candidates = obj.get("candidates",[])
        if len(candidates)>1:
            raise Refused("Only one Gemini candidate is supported")
        if candidates:
            if self.finish_reason:
                raise Refused("Unexpected candidate after terminal")
            c=candidates[0]
            for p in c.get("content",{}).get("parts",[]):
                self.parts.append(p)
                if "functionCall" in p:
                    f=p["functionCall"]
                    # Native argument streaming is not requested. Never dispatch unfinished arguments.
                    if set(f) - {"id", "name", "args"}:
                        raise Refused("Unsupported or partial native function arguments")
                    if f["name"] not in self.allowed or not isinstance(f.get("args",{}),dict):
                        raise Refused("Unadvertised tool or unsupported arguments")
                    if not any(i["type"]=="function_call" for i in self.items) and not p.get("thoughtSignature"):
                        raise Refused("Missing first function-call signature")
                    item=dict(type="function_call",id=ident("fc_"),call_id=ident("gem_call_"),
                              name=f["name"],arguments=wire(f.get("args",{})))
                    self.items.append(item)
                elif p.get("thought") and p.get("text"):
                    if not self.has_reasoning and not self.items:
                        self.has_reasoning = True
                        self.event("response.output_item.added", output_index=0,
                                   item={"type":"reasoning","id":self.rid+"_r","summary":[]})
                    if self.has_reasoning:
                        self.thought += p["text"]
                        self.event("response.reasoning_summary_text.delta",item_id=self.rid+"_r",output_index=0,
                                   summary_index=0,delta=p["text"])
                elif p.get("text"):
                    if not self.text:
                        self.items.append(dict(type="message",id=self.mid,role="assistant",content=[],status="in_progress"))
                        self.text_index=len(self.items)-1
                        self.event("response.output_item.added",output_index=self.text_index+int(self.has_reasoning),item=dict(self.items[-1]))
                    self.text += p["text"]
                    self.event("response.output_text.delta",item_id=self.mid,output_index=self.text_index+int(self.has_reasoning),
                               content_index=0,delta=p["text"])
                elif set(p)-{"text","thought","thoughtSignature"}:
                    raise Refused("Unsupported native Part")
            self.finish_reason=c.get("finishReason")
        # Interim cumulative usage cannot settle a truncated stream.
        if self.finish_reason and obj.get("usageMetadata") is not None:
            self.usage=obj["usageMetadata"]

    def finish(self, history):
        ok=self.finish_reason=="STOP"
        if ok and self.require_call and not any(i["type"] == "function_call" for i in self.items):
            raise Refused("Required function call missing from upstream response")
        if self.finish_reason not in ("STOP","MAX_TOKENS") or (ok and not self.items):
            raise Refused("Missing or unsupported upstream terminal")
        status="completed" if ok else "incomplete"
        if self.text:
            self.items[self.text_index].update(status=status,content=[{"type":"output_text","text":self.text}])
        items=[i for i in self.items if ok or i["type"]!="function_call"]
        if ok:
            history.save(self.rid,self.parts,items)
        reasoning = []
        if self.has_reasoning:
            reasoning = [{"type":"reasoning","id":self.rid+"_r","summary":[{"type":"summary_text","text":self.thought}]}]
            self.event("response.output_item.done", output_index=0, item=reasoning[0])
        for index,item in enumerate(items,start=len(reasoning)):
            if item["type"]=="function_call":
                self.event("response.output_item.added",output_index=index,item=dict(item,arguments=""))
                self.event("response.function_call_arguments.delta",item_id=item["id"],output_index=index,delta=item["arguments"])
            self.event("response.output_item.done",output_index=index,item=item)
        response=dict(id=self.rid,status=status,output=reasoning+items)
        if not ok:
            response["incomplete_details"]={"reason":"max_output_tokens"}
        try:
            cost(self.usage)
        except Refused:
            pass  # Missing or inconsistent counters remain pending in the ledger.
        else:
            u=self.usage
            response["usage"]=dict(input_tokens=u["promptTokenCount"],
                                   output_tokens=u["candidatesTokenCount"]+u.get("thoughtsTokenCount",0),
                                   total_tokens=u["totalTokenCount"])
        self.event("response."+status,response=response)

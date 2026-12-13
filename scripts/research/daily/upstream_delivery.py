"""Research-driver gate between Native termination and complete model delivery."""
import hashlib


def _body_key(message):
    if message.get("type") != "message" or message.get("role") != "assistant":
        return None
    body = "".join(part["text"] for part in message.get("content", [])
                   if part.get("type") == "output_text" and isinstance(part.get("text"), str))
    return (message.get("id"), hashlib.sha256(body.encode()).digest())


def _harmony_binding(frames, expected):
    # vLLM 0.26 rebuilds Harmony IDs in the terminal output array. Bind only
    # a unique, completed assistant item with an otherwise identical envelope.
    if [e["type"] for e in frames] != [
        "response.created", "response.output_item.added", "response.output_item.done", "response.completed"
    ]:
        return None
    created, added, done, terminal = frames
    seq = [e.get("sequence_number") for e in frames]
    if not all(type(x) is int for x in seq) or seq != sorted(set(seq)):
        return None
    start, end = created.get("response") or {}, terminal.get("response") or {}
    rid = start.get("id")
    if not (isinstance(rid, str) and rid and rid == end.get("id")
            and start.get("model") == end.get("model") == "gpt-oss-20b"
            and start.get("status") == "in_progress" and end.get("status") == "completed"
            and not end.get("error") and not end.get("incomplete_details")):
        return None
    index = done.get("output_index")
    output = end.get("output") or []
    if not (type(index) is int and index >= 0 and index == added.get("output_index")
            and index == len(output) - 1 and all(x.get("type") == "reasoning" for x in output[:index])):
        return None
    first, streamed, final = added["item"], done["item"], output[index]
    native_id, final_id = expected[0], final.get("id")
    if not (isinstance(native_id, str) and native_id and isinstance(final_id, str) and final_id
            and final_id != native_id and first.get("id") == native_id
            and first.get("role") == "assistant" and first.get("status") == "in_progress"
            and streamed.get("status") == "completed" and _body_key(streamed) == expected
            and dict(final, id=native_id) == streamed
            and all(x.get("id") not in (native_id, final_id) for x in output[:index])):
        return None
    return {"response_id": rid, "output_index": index, "stream_item_id": native_id,
            "terminal_item_id": final_id, "body_sha256": expected[1].hex()}


class UpstreamDelivery:
    def __init__(self, *, harmony=False):
        self.messages = {}
        self.terminals = {}
        self.harmony_frames = {} if harmony else None

    def observe(self, request_id, event):
        kind = event.get("type")
        if self.harmony_frames is not None and (
            kind in ("response.created", "response.completed", "response.incomplete", "response.failed")
            or (kind in ("response.output_item.added", "response.output_item.done")
                and (event.get("item") or {}).get("type") != "reasoning")
        ):
            self.harmony_frames.setdefault(request_id, []).append(event)
        if kind == "response.output_item.done":
            key = _body_key(event.get("item") or {})
            if key:
                self.messages.setdefault(request_id, set()).add(key)
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            response = event.get("response") or {}
            # Some versions only emit the actual items in output_item.done.
            output = {key for item in response.get("output") or [] if (key := _body_key(item))}
            status = response.get("status")
            details = response.get("incomplete_details") or {}
            self.terminals.setdefault(request_id, set()).add(
                (kind, status, details.get("reason"), frozenset(output)))

    def classify(self, native, request_id):
        if not native["delivery_complete"]:
            return native
        terminals = self.terminals.get(request_id, set())
        updated = dict(native, upstream_request_id=request_id)
        failure = "upstream_terminal_unverified"
        if len(terminals) == 1:
            kind, status, detail, final_messages = next(iter(terminals))
            updated.update(upstream_status=status, upstream_incomplete_reason=detail)
            if status == "incomplete":
                failure = "upstream_incomplete"
            elif kind == "response.completed" and status == "completed":
                expected = (native["item_id"], hashlib.sha256(native["answers"][-1].encode()).digest())
                if expected in (final_messages or self.messages.get(request_id, set())):
                    return updated
                if self.harmony_frames is not None and request_id:
                    binding = _harmony_binding(self.harmony_frames.get(request_id, []), expected)
                    if binding:
                        return dict(updated, harmony_id_binding=binding)
                failure = "upstream_final_message_unverified"
        updated.update(delivery_complete=False, partial_answers=native["answers"],
                       answers=[], reason=failure)
        return updated

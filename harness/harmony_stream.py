"""Bind vLLM's nullable terminal reasoning status to its explicit stream proof."""
import hashlib
import json


def _digest(item):
    # Harmony regenerates the reasoning id. Match every other field except status.
    body = {k: v for k, v in item.items() if k not in ("id", "status")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).digest()


class HarmonyReasoningProof:
    """One leading reasoning item, one stream. Never edit raw events or answer items."""

    def __init__(self):
        self.seq = 0
        self.stage = "created"
        self.text = hashlib.sha256()
        self.rid = self.iid = self.digest = None

    def observe(self, event):
        if self.stage == "closed":
            return event
        try:
            if (type(event["sequence_number"]) is not int or event["sequence_number"] != self.seq
                    or not self._advance(event)):
                self.stage = "closed"
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
            self.stage = "closed"
        self.seq += 1
        if self.stage != "verified":
            return event
        self.stage = "closed"
        response = event["response"]
        reasoning, answer = response["output"]
        return dict(event, response=dict(response, output=[dict(reasoning, status="completed"), answer]))

    def _matches(self, text):
        return bool(text) and hashlib.sha256(text.encode("utf-8")).digest() == self.text.digest()

    def _advance(self, event):
        kind = event["type"]
        if self.stage in ("created", "in_progress") and kind == "response." + self.stage:
            resp = event["response"]
            if self.stage == "created":
                self.rid = resp["id"]
                self.stage = "in_progress"
            else:
                self.stage = "added"
            return (isinstance(self.rid, str) and self.rid and resp["id"] == self.rid
                    and resp["model"] == "gpt-oss-20b" and resp["status"] == "in_progress"
                    and resp.get("error") is None)
        if self.stage == "answer":
            if kind == "response.completed":
                resp = event["response"]
                reasoning, answer = resp["output"]
                self.stage = "verified"
                return (resp["id"] == self.rid and resp["model"] == "gpt-oss-20b"
                        and resp["status"] == "completed" and resp.get("error") is None
                        and resp.get("incomplete_details") is None
                        and reasoning["id"].startswith("rs_") and reasoning["id"] != answer["id"]
                        and reasoning["status"] is None and _digest(reasoning) == self.digest
                        and answer["type"] in ("message", "function_call") and answer["status"] == "completed")
            return (event.get("output_index") == 1 and event.get("item_id") != self.iid
                    and event.get("item", {}).get("id") != self.iid
                    and not kind.startswith("response.reasoning"))
        if type(event["output_index"]) is not int or event["output_index"] != 0:
            return False
        if kind == "response.output_item.added" and self.stage == "added":
            item = event["item"]
            self.iid = item["id"]
            self.stage = "part"
            return (self.iid.startswith("msg_") and item["type"] == "reasoning"
                    and item["status"] == "in_progress")
        if kind == "response.output_item.done" and self.stage == "done":
            item = event["item"]
            self.digest = _digest(item)
            self.stage = "answer"
            part, = item["content"]
            return (item["id"] == self.iid and item["type"] == "reasoning" and item["status"] == "completed"
                    and part["type"] == "reasoning_text" and self._matches(part["text"]))
        if event["item_id"] != self.iid or event["content_index"] != 0:
            return False
        if kind == "response.reasoning_part.added" and self.stage == "part":
            self.stage = "text"
            return event["part"] == {"type": "reasoning_text", "text": ""}
        if kind == "response.reasoning_text.delta" and self.stage == "text":
            self.text.update(event["delta"].encode("utf-8"))
            return True
        if kind == "response.reasoning_text.done" and self.stage == "text":
            self.stage = "part_done"
            return self._matches(event["text"])
        if kind == "response.reasoning_part.done" and self.stage == "part_done":
            self.stage = "done"
            return event["part"]["type"] == "reasoning_text" and self._matches(event["part"]["text"])
        return False

"""Ablate only the attested publication on the actual Responses transport."""
from collections import Counter
from hashlib import sha256
import json
import threading

from harness.responses_bridge import ProviderHistoryBridge
from research.goal_view_condition import prepare_goal_view


class CloudBridge(ProviderHistoryBridge):
    def __init__(self, *args, arm, cfg, admission, **kwargs):
        super().__init__(*args, **kwargs)
        self.arm = arm
        self.cfg = cfg
        self.admission = admission
        self.counts = Counter()
        self.sequence = 0
        self.capture_lock = threading.Lock()
        self.failure = None

    def restore_runtime_context(self, request, *, compact=False):
        with self.capture_lock:
            try:
                if self.failure:
                    raise ValueError(self.failure)
                self.admission()
                q, decisions = super().restore_runtime_context(request, compact=compact)
                source, = [d for d in decisions if d.get("source") == "published_host_snapshot"]
                iid = source["input_id"]
                self.counts[iid] += 1
                if self.counts[iid] > self.cfg["requests_per_turn"]:
                    raise ValueError("Cloud Turn request budget exhausted")
                compact = source["kind"] == "host_context_deferred_for_compaction"
                with self._lock:
                    state = self._runtime_context
                blocks, _, _ = self._bounded_blocks(state["blocks"])
                view = json.loads(blocks["uaea.goal_hypotheses"]["value"])
                if not compact:
                    view_digest = sha256(json.dumps(view, ensure_ascii=False).encode()).hexdigest()
                    if view_digest != source["goal_value_sha256"]:
                        raise ValueError("Goal publication changed during preparation")
                    q["max_output_tokens"] = min(q.get("max_output_tokens") or self.cfg["output_tokens"],
                                                 self.cfg["output_tokens"])
                q, proof = prepare_goal_view(q, self.arm, expected_view=view, compact=compact,
                                             current_index=source["current_goal_index"])
                self.sequence += 1
                folder = self.journal_path.parent
                proof["expected_view"] = view
                (folder / f"projection-proof-{self.sequence}.json").write_text(json.dumps(proof, ensure_ascii=False))
                if not proof["valid"]:
                    raise ValueError("Invalid outbound Goal view: " + repr(proof["reasons"]))
                (folder / f"actual-projected-request-{self.sequence}.json").write_text(json.dumps(q, ensure_ascii=False))
                return q, decisions
            except Exception as exc:
                self.failure = str(exc) or type(exc).__name__
                (self.journal_path.parent / "request-refusal.json").write_text(json.dumps({"reason": self.failure}))
                raise ValueError(self.failure) from exc

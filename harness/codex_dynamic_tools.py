from __future__ import annotations

import json
import hashlib
import sys
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .recovery_observation import recovery_observation
from .observation_boundary import (
    CapabilityInputError, scoped_failure, factual_web_message, observation_boundary, model_web_artifacts,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PHASE1_ROOT = PROJECT_ROOT / "runtime" / "phase1-runtime"
if str(PHASE1_ROOT) not in sys.path:
    sys.path.insert(0, str(PHASE1_ROOT))

from runtime.action_request import ActionRequest  # noqa: E402
from runtime.capability import ToolResult  # noqa: E402
from runtime.semantic_observation import ExecutionObservation  # noqa: E402


IDENTITY_FIELDS = frozenset({
    "title", "url", "path", "handle", "content_ref", "source_kind", "source_id",
    "source_event_id", "observation_id", "request_id", "thread_id", "turn_id",
    "item_id", "event_id", "call_id", "owner", "scope", "sha256", "hash",
    "object_id", "effective_state_id", "access_event_id", "web_source_id", "location",
})


def _successful_decision_view(decision: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the accepted receipt on wire; the complete decision remains in the Host trace."""
    return {
        **{key: deepcopy(decision[key]) for key in (
            "schema", "action_id", "input_id", "workflow_id", "effective_state_id",
            "policy_reference", "allowed", "reason", "retryable", "authorization",
            "request_satisfaction", "effective_parameters", "parameter_sources",
        ) if key in decision},
        "full_decision_sha256": hashlib.sha256(json.dumps(
            decision, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        "detail_scope": "summary; full decision in Host trajectory",
    }


@dataclass(frozen=True)
class DynamicToolBinding:
    """Explicit mapping from an app-server tool name to a UAEA capability."""

    capability: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]

    @classmethod
    def from_registry(
        cls,
        registry: Any,
        capability: str,
        *,
        description: str,
        input_schema: Mapping[str, Any],
    ) -> "DynamicToolBinding":
        metadata = registry.capability_metadata.get(capability)
        if metadata is None:
            raise ValueError(f"Capability is not registered: {capability}")
        return cls(
            capability=metadata.name,
            tool_name=metadata.tool_name,
            description=description,
            input_schema=dict(input_schema),
        )

    def to_app_server_spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "name": self.tool_name,
            "description": self.description,
            "inputSchema": dict(self.input_schema),
        }


@dataclass(frozen=True)
class HarnessToolDispatch:
    thread_id: str
    turn_id: str
    call_id: str
    tool_name: str
    action_request: ActionRequest
    tool_result: ToolResult
    observation: ExecutionObservation
    semantic_validation: dict[str, Any] | None = None
    max_output_chars: int = 4000
    execution_decision: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.tool_result.ok

    def to_app_server_response(self, *, legacy_document_projection: bool = False) -> dict[str, Any]:
        data = _model_visible_tool_data(
            self.observation.capability,
            self.tool_result.data,
        )
        if self.execution_decision is not None:
            data["execution_decision"] = (
                _successful_decision_view(self.execution_decision)
                if self.tool_result.ok and self.execution_decision.get("allowed") is True
                else deepcopy(self.execution_decision)
            )
        if data.get("execution_status") == "validation_failed" and self.execution_decision is None:
            if self.semantic_validation is not None:
                for key in ("active_constraints", "effective_state_id", "authorization"):
                    data[key] = self.semantic_validation[key]
                data["policy_validation_passed"] = self.semantic_validation["valid"]
                if self.observation.capability == "web.search":
                    data["authorization"] = {**data["authorization"], "scope": "web.provider_fallback"}
            if self.observation.capability == "web.search" and data.get("http_attempted") is False:
                data.setdefault("requested_provider", self.action_request.parameters.get("provider"))
                data.setdefault("actual_provider", None)
            recovery = recovery_observation(data)
            if recovery is not None:
                data["recovery"] = recovery
                data["authorization"] = recovery["authorization"]
        if data.get("execution_succeeded") is False:
            recovery = recovery_observation(data)
            if recovery is not None:
                data["recovery"] = recovery
        if self.observation.capability in {"web.search", "web.fetch"}:
            data["observation_boundary"] = observation_boundary()
        payload = {
            "ok": self.tool_result.ok,
            "capability": self.observation.capability,
            "tool": self.observation.tool_name,
            "status": data.get("execution_status", self.observation.status),
            "message": factual_web_message(self.observation.capability, data, self.observation.message),
            "identity": {"thread_id": self.thread_id, "turn_id": self.turn_id,
                         "call_id": self.call_id, "observation_id": self.observation.observation_id},
            "data": data,
        }
        text = (_bounded_json_text(payload, self.max_output_chars, legacy_document_projection=True)
                if legacy_document_projection else _bounded_json_text(payload, self.max_output_chars))
        return {
            "success": self.tool_result.ok,
            "contentItems": [{"type": "inputText", "text": text}],
        }

    def to_trace_metadata(self) -> dict[str, Any]:
        return {
            "harness": {
                "thread_id": self.thread_id,
                "turn_id": self.turn_id,
                "call_id": self.call_id,
                "tool_name": self.tool_name,
            },
            "action_request": self.action_request.to_dict(),
            "execution_observation": self.observation.to_event_metadata(),
            "semantic_validation": dict(self.semantic_validation or {}),
            **({"execution_decision": deepcopy(self.execution_decision)}
               if self.execution_decision is not None else {}),
        }


class HarnessDynamicToolAdapter:
    """Translate app-server dynamic tool calls into the frozen UAEA boundary."""

    def __init__(
        self,
        registry: Any,
        bindings: list[DynamicToolBinding] | tuple[DynamicToolBinding, ...],
        *,
        max_output_chars: int = 4000,
        execution_boundary: Any | None = None,
        inline_interpretation: bool = True,
    ) -> None:
        self.registry = registry
        self.execution_boundary = execution_boundary
        self.inline_interpretation = inline_interpretation
        self.bindings = tuple(bindings)
        self.max_output_chars = max(1, int(max_output_chars))
        self._bindings_by_tool = {binding.tool_name: binding for binding in self.bindings}
        self._semantic_state_adapter: Any | None = None
        if len(self._bindings_by_tool) != len(self.bindings):
            raise ValueError("Duplicate Harness dynamic tool name")

    def bind_semantic_state_adapter(self, adapter: Any) -> None:
        self._semantic_state_adapter = adapter

    def dynamic_tools(self) -> list[dict[str, Any]]:
        specs = [deepcopy(binding.to_app_server_spec()) for binding in self.bindings]
        if self.execution_boundary is not None and self.inline_interpretation:
            from .semantic_interpretation import INTERPRETATION_SCHEMA
            for spec in specs:
                properties = spec["inputSchema"].setdefault("properties", {})
                if "_uaea_interpretation" in properties:
                    raise ValueError("Reserved interpretation transport field")
                properties["_uaea_interpretation"] = deepcopy(INTERPRETATION_SCHEMA)
        return specs

    def dispatch(
        self,
        params: Mapping[str, Any],
        *,
        objective: str = "",
    ) -> HarnessToolDispatch:
        thread_id = str(params.get("threadId") or "")
        turn_id = str(params.get("turnId") or "")
        call_id = str(params.get("callId") or "")
        tool_name = str(params.get("tool") or "")
        arguments = _arguments(params.get("arguments"))
        binding = self._bindings_by_tool.get(tool_name)
        semantic_validation: dict[str, Any] | None = None

        if binding is not None and self.execution_boundary is not None:
            boundary = (self.execution_boundary.for_context(thread_id, turn_id)
                        if hasattr(self.execution_boundary, "for_context")
                        else self.execution_boundary)
            # Decode only. Interpretation never becomes authority via Codex metadata.
            from .semantic_interpretation import record_interpretation
            # When not offered, preserve unsolicited metadata on the proposal
            # for an ordinary, identity-bound rejection by the shared contract.
            interpretation = arguments.pop("_uaea_interpretation", None) if self.inline_interpretation else None
            if interpretation is not None:
                contract = boundary.resolve_contract()
                record_interpretation(
                    boundary.store, contract.workflow_id, contract.input_id,
                    interpretation, model_event_id=f"action:{contract.workflow_id}:{call_id}",
                )
            proposal = ActionRequest(binding.capability, arguments, request_id=call_id)
            outcome = boundary.execute(proposal, objective=objective, turn_id=turn_id)
            return HarnessToolDispatch(
                thread_id=thread_id, turn_id=turn_id, call_id=call_id, tool_name=tool_name,
                action_request=outcome.action, tool_result=outcome.result,
                observation=outcome.observation, max_output_chars=self.max_output_chars,
                execution_decision=outcome.decision,
            )

        if binding is None:
            action_request = ActionRequest(
                capability=f"harness.unknown.{tool_name or 'tool'}",
                parameters=arguments,
                request_id=call_id,
            )
            result = ToolResult(
                False,
                f"Unknown Harness dynamic tool: {tool_name}",
                {"tool": tool_name, "capability": action_request.capability},
            )
            observation_tool_name = tool_name or "unknown"
        else:
            action_request = ActionRequest(
                capability=binding.capability,
                parameters=arguments,
                request_id=call_id,
            )
            if self._semantic_state_adapter is not None:
                semantic_validation = self._semantic_state_adapter.validate_tool_action(
                    thread_id,
                    action_request.capability,
                    action_request.parameters,
                    turn_id=turn_id,
                    call_id=call_id,
                )
            if semantic_validation is not None and not semantic_validation.get("valid"):
                conflicts = list(semantic_validation.get("conflicts") or [])
                result = ToolResult(
                    False,
                    "Action rejected by UAEA semantic authority: "
                    + "; ".join(conflicts),
                    {
                        "capability": binding.capability,
                        "tool": binding.tool_name,
                        "execution_status": "validation_failed",
                        "execution_succeeded": False,
                        "http_attempted": False,
                        "reason": "semantic_constraint_conflict",
                        "failure_explanation": "Action was rejected before execution by UAEA semantic validation.",
                        "requested_provider": arguments.get("provider"),
                        "actual_provider": None,
                        "fallback_occurred": False,
                        "error_kind": "semantic_validation",
                        "semantic_status": "constraint_conflict",
                        "retryable": True,
                        "active_constraints": semantic_validation.get("active_constraints", []),
                        "effective_state_id": semantic_validation.get("effective_state_id", ""),
                        "semantic_items": semantic_validation.get("semantic_items", []),
                        "proposed_action": semantic_validation.get("proposed_action", {}),
                        "conflicts": conflicts,
                        "retry_instruction": (
                            "Retry with an action that satisfies the active semantic "
                            "constraints and their ownership/scope; do not change "
                            "the user's policy or silently rewrite the proposed action."
                        ),
                        "provenance": semantic_validation.get("provenance", {}),
                        "authorization": semantic_validation.get("authorization", {}),
                    },
                )
            else:
                try:
                    result = self.registry.execute_capability(
                        action_request.capability,
                        action_request.parameters,
                        objective or f"Harness dynamic tool call: {binding.capability}",
                    )
                except CapabilityInputError as exc:
                    result = exc.tool_result()
            observation_tool_name = binding.tool_name

        if action_request.capability in {"document.read_section", "fs.list"}:
            result.data.setdefault("execution_succeeded", result.ok)
        result.data = scoped_failure(action_request.capability, result.data)
        observation = ExecutionObservation.from_tool_result(observation_tool_name, result)
        return HarnessToolDispatch(
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call_id,
            tool_name=tool_name,
            action_request=action_request,
            tool_result=result,
            observation=observation,
            semantic_validation=semantic_validation,
            max_output_chars=self.max_output_chars,
        )


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(decoded, dict):
            return decoded
    return {}


def _model_visible_tool_data(capability: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Project capability output for the Harness model without mutating provenance."""

    projected = model_web_artifacts(data) if capability in {"web.search", "web.fetch"} else dict(data)
    if isinstance(projected.get("search_transport"), dict):
        projected["search_transport"] = {key: value for key, value in projected["search_transport"].items()
                                          if key != "diagnostics"}
    if capability in {"web.search", "web.fetch"}:
        projected.pop("network_diagnostics", None)
        # This generated block duplicates source_excerpt and needlessly consumes
        # its budget. Keep Host data/blocks intact; project one evidence surface.
        if isinstance(projected.get("source_excerpt"), dict):
            projected.pop("bounded_evidence_block", None)
    if capability in {"web.search", "web.fetch"} and data.get("execution_succeeded") is False:
        projected = {key: data[key] for key in (
            "capability", "tool", "access_event_id", "web_source_id", "access_status", "status",
            "execution_status", "execution_succeeded", "http_attempted", "reason",
            "evidence_counts", "evidence_boundary", "recovery", "transport_failure",
            "failure_explanation", "requested_provider", "actual_provider", "fallback_occurred",
            "acquisition_backend",
            "fallback_reason", "requested_constraints", "http_status", "error", "error_kind",
            "semantic_status", "retryable", "retry_instruction",
            "failure_scope", "global_web_availability", "failure_stage", "semantic_resolution_id",
            "validation_source", "unsupported_fields",
            "evidence_status", "evidence_evaluation", "citable_results",
            "active_constraints", "effective_state_id", "semantic_items",
            "proposed_action", "conflicts", "authorization",
        ) if key in data}
        if data.get("error_kind") == "semantic_validation" and "recommended_next_action" in data:
            projected["recommended_next_action"] = data["recommended_next_action"]
        if data.get("error_kind") == "semantic_validation":
            projected["semantic_items"] = [
                {"item_id": item["object_id"], "owner": item["owner"],
                 "scope": item["metadata"]["scope"], "value": item["metadata"]["value"],
                 "provenance": {key: item["metadata"]["provenance"].get(key)
                                for key in ("thread_id", "turn_id", "event_id")}}
                for item in data.get("semantic_items", [])
            ]
            authorization = data.get("authorization", {})
            projected["authorization"] = {
                "state": authorization.get("state"), "model_proposal": authorization.get("model_proposal"),
                "source_items": [{"item_id": item["object_id"], "owner": item["owner"],
                                  "scope": item["metadata"]["scope"],
                                  "source_turn_id": item["metadata"]["provenance"].get("turn_id")}
                                 for item in authorization.get("source_items", [])],
            }
        return projected
    if projected.get("error_kind") == "semantic_validation" and "semantic_items" in projected:
        projected["semantic_items"] = [
            {"item_id": item["object_id"], "owner": item["owner"], "status": item["status"],
             "kind": item["metadata"]["kind"], "scope": item["metadata"]["scope"],
             "value": item["metadata"]["value"],
             "provenance": {key: item["metadata"]["provenance"].get(key)
                            for key in ("thread_id", "turn_id", "event_id")}}
            for item in projected["semantic_items"]
        ]
    if (data.get("evidence_boundary") or {}).get("schema") == "uaea.evidence_boundary.v1":
        # UAEA origin/citation facts are independent of lexical relevance diagnostics.
        return projected
    if capability != "web.search":
        return projected

    contract = projected.get("search_contract")
    eligibility = projected.get("evidence_eligibility")
    candidate_status = ""
    if isinstance(contract, Mapping):
        candidate_status = str(contract.get("candidate_status") or "")
    if not candidate_status and isinstance(eligibility, Mapping):
        candidate_status = str(eligibility.get("candidate_status") or "")

    if candidate_status != "low_relevance":
        return projected

    # Raw results remain in the ToolResult/SQLite/trajectory provenance path.
    # The App Server receives only the bounded semantic outcome.
    for key in (
        "raw_search_results",
        "raw_results_before_filtering",
        "raw_result_domains",
        "raw_search_result_domains",
        "search_results",
        "candidate_evidence_results",
        "citable_results",
    ):
        if key in projected:
            projected[key] = []
    projected["bounded_evidence_block"] = (
        "[WEB SEARCH RESULT CONTRACT]\n"
        "candidate_status: low_relevance\n"
        "citable_results: 0\n"
        "action: revise_query\n"
        "citation_policy: do not cite or summarize low-relevance raw search results as evidence."
    )
    projected["model_visible_evidence"] = {
        "candidate_status": "low_relevance",
        "citable_results": [],
        "recommended_next_action": "revise_query",
        "citation_policy": (
            "Do not cite or summarize low-relevance raw search results as evidence."
        ),
    }
    return projected


def _bounded_json_text(payload: dict[str, Any], max_chars: int, *, legacy_document_projection: bool = False) -> str:
    budget = max(1, int(max_chars))
    data = payload.get("data", {})
    if isinstance(data, dict) and data.get("recovery"):
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) <= budget:
            return text
        compact = {key: payload[key] for key in ("ok", "capability", "tool", "status", "identity") if key in payload}
        compact["message"] = _truncate_text(str(payload.get("message") or ""), 120)
        compact["data"] = {key: data[key] for key in (
            "execution_status", "execution_succeeded", "http_attempted", "reason",
            "requested_provider", "actual_provider", "fallback_occurred", "recovery",
            "error_kind", "semantic_status", "active_constraints", "effective_state_id",
            "semantic_items", "authorization", "retryable", "retry_instruction",
            "validation_source", "policy_validation_passed", "observation_boundary", "transport_failure",
            "failure_scope", "global_web_availability", "http_status", "failure_stage",
        ) if key in data}
        if "error" in data:
            compact["data"]["error"] = _truncate_text(str(data["error"]), 400)
        text = json.dumps(compact, ensure_ascii=False, default=str)
        if len(text) > budget:
            for key in ("active_constraints", "effective_state_id", "semantic_items",
                        "authorization", "retryable", "retry_instruction", "semantic_status"):
                compact["data"].pop(key, None)
            text = json.dumps(compact, ensure_ascii=False, default=str)
        if len(text) > budget:
            raise ValueError("Tool rejection recovery contract exceeds projection budget")
        return text
    if (payload.get("capability") == "web.search" and isinstance(data, dict)
            and data.get("execution_succeeded") is True):
        return _bounded_search_evidence(payload, budget)
    if (payload.get("capability") == "web.fetch" and isinstance(data, dict)
            and data.get("execution_succeeded") is True and isinstance(data.get("source_excerpt"), dict)):
        return _bounded_fetch_evidence(payload, budget)
    if (not legacy_document_projection
            and payload.get("capability") in {"document.read_file", "document.read_section"}
            and payload.get("ok") is True and isinstance(data, dict)
            and isinstance(data.get("content"), str)
            and data.get("execution_succeeded") is not False
            and (data.get("execution_decision") or {}).get("allowed") is not False):
        from .document_projection import bounded_document_receipt
        return bounded_document_receipt(payload, budget)
    for candidate in (
        payload,
        _bounded_payload(payload, string_limit=800, list_limit=10),
        _bounded_payload(payload, string_limit=240, list_limit=6),
        _bounded_payload(payload, string_limit=80, list_limit=3),
        _minimal_payload(payload),
    ):
        candidate = _finalize_excerpt(payload, candidate)
        text = json.dumps(candidate, ensure_ascii=False, default=str)
        if len(text) <= budget:
            return text
    fallback = {
        "ok": bool(payload.get("ok")),
        "capability": str(payload.get("capability") or ""),
        "tool": str(payload.get("tool") or ""),
        "status": str(payload.get("status") or ""),
        "message": _truncate_text(str(payload.get("message") or ""),
                                  min(120, max(20, budget // 4)) if isinstance(data, dict) and data.get("observation_boundary")
                                  else max(20, budget // 4)),
        "data": _fallback_data(payload, budget),
    }
    if "identity" in payload:
        fallback["identity"] = payload["identity"]
    text = json.dumps(fallback, ensure_ascii=False, default=str)
    if len(text) > budget:
        raise ValueError("Tool result identity/contract exceeds projection budget")
    return text



def _finalize_excerpt(original: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Hash exactly the supplied source prefix, never a generated truncation suffix."""
    source = original.get("data", {}).get("source_excerpt")
    if not isinstance(source, dict) or not isinstance(source.get("text"), str):
        return candidate
    candidate = deepcopy(candidate)
    target = candidate.get("data", {}).get("source_excerpt")
    if not isinstance(target, dict) or not isinstance(target.get("text"), str):
        return candidate
    text = source["text"]
    if hashlib.sha256(text.encode()).hexdigest() != source.get("text_sha256"):
        candidate["data"].pop("source_excerpt", None)
        candidate["data"]["source_excerpt_status"] = "invalid_acquired_excerpt_hash"
        return candidate
    supplied = text[:len(target["text"])]
    target.update(text=supplied, text_sha256=hashlib.sha256(supplied.encode()).hexdigest())
    if "start_char" in source:
        end = source["start_char"] + len(supplied)
        total = source["extracted_text_chars"]
        target.update(end_char=end, has_more=end < total, next_start_char=end if end < total else None)
    if supplied != text:
        target["projection"] = {
            "acquired_text_sha256": source["text_sha256"],
            "acquired_chars": len(text), "supplied_chars": len(supplied),
            "truncated": True, "scope": "prefix_only_not_full_page",
        }
    return candidate



def _recompute_fetch_yield(data: dict[str, Any]) -> None:
    """Recompute fetch_yield strictly from the final delivered source_excerpt on the wire."""
    fy_in = data.get("fetch_yield")
    if not isinstance(fy_in, dict):
        return
    fy = deepcopy(fy_in)
    ex_status = data.get("source_excerpt_status")
    excerpt = data.get("source_excerpt")
    if ex_status:
        fy["projected_chars"] = 0
        fy["excerpt_withdrawn"] = True
        fy["excerpt_withdrawn_reason"] = str(ex_status)
        fy["has_new_usable_evidence"] = False
    elif isinstance(excerpt, dict) and isinstance(excerpt.get("text"), str):
        actual_chars = len(excerpt["text"])
        fy["projected_chars"] = actual_chars
        fy["excerpt_withdrawn"] = False
        fy["excerpt_withdrawn_reason"] = None
        fy["has_new_usable_evidence"] = bool(
            fy.get("http_ok") is True
            and fy.get("static_html_low_yield") is not True
            and fy.get("continuation_failed") is not True
            and actual_chars > 0
        )
    else:
        fy["projected_chars"] = 0
        fy["excerpt_withdrawn"] = False
        fy["has_new_usable_evidence"] = False
    data["fetch_yield"] = fy


def _fetch_projection_wire(original: dict[str, Any], candidate: dict[str, Any]) -> str:
    candidate = _finalize_excerpt(original, candidate)
    data = candidate["data"]
    _recompute_fetch_yield(data)
    excerpt = data.get("source_excerpt")
    if data.get("source_excerpt_status"):
        candidate["message"] = "Fetch succeeded; source excerpt withheld: " + data["source_excerpt_status"]
    elif isinstance(excerpt, dict) and "extracted_text_chars" in excerpt:
        if excerpt.get("has_more"):
            candidate["message"] = (
                "Partial extracted text only. More saved text is available: call web_fetch "
                "with the same url and source_event_id, start_char=next_start_char. "
                "This does not prove the page supports a conclusion.")
        else:
            candidate["message"] = (
                "End of saved extracted text; not a guarantee of full-page coverage "
                "or semantic support.")
    return json.dumps(candidate, ensure_ascii=False, default=str, separators=(",", ":"))


def _bounded_fetch_evidence(payload: dict[str, Any], budget: int) -> str:
    """Reserve the existing output budget for source text, not repeated audit detail."""
    original_wire = _fetch_projection_wire(payload, payload)
    if len(original_wire) <= budget:
        return original_wire
    data = payload["data"]
    projected = {key: deepcopy(data[key]) for key in (
        "access_event_id", "web_source_id", "url", "title",
        "execution_status", "execution_succeeded", "http_attempted", "http_status", "reason",
        "content_sha256", "source_excerpt", "temporal_facts", "observation_boundary",
        "acquisition_mode", "snapshot_http_status",
        "fetch_yield", "dns_resolution_mode",
    ) if key in data}
    # URL/access_event_id/source_excerpt already identify this source. The
    # duplicate evidence-reference object remains in the full Host observation.
    decision = data.get("execution_decision")
    if isinstance(decision, dict):
        projected["execution_decision"] = {
            **{key: deepcopy(decision[key]) for key in (
                "action_id", "input_id", "workflow_id", "effective_state_id",
                "policy_reference", "allowed", "reason", "retryable", "authorization",
                "request_satisfaction", "effective_parameters", "parameter_sources") if key in decision},
            "full_decision_sha256": hashlib.sha256(json.dumps(
                decision, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
            "detail_scope": "summary; full decision in Host trajectory",
        }
    metrics = data.get("projection_metrics") or {}
    projected["evidence_extent"] = {
        "snapshot_content_chars": metrics.get("source_chars"),
        "acquired_excerpt_chars": len(data["source_excerpt"].get("text", "")),
        "scope": "extracted_excerpt_not_full_document",
    }
    candidate = {key: deepcopy(payload[key]) for key in
                 ("ok", "capability", "tool", "status", "identity") if key in payload}
    candidate["message"] = ""  # Filled from the actual supplied range, not verbose audit prose.
    candidate["data"] = projected
    text = projected["source_excerpt"].get("text", "")
    full_wire = _fetch_projection_wire(payload, candidate)
    if len(full_wire) <= budget:
        return full_wire
    # Find the largest exact source prefix that fits; never truncate identity,
    # authorization, temporal facts or decision outcome to make space.
    best = None
    low, high = 0, len(text)
    while low <= high:
        count = (low + high) // 2
        trial = deepcopy(candidate)
        trial["data"]["source_excerpt"]["text"] = text[:count]
        trial = _finalize_excerpt(payload, trial)
        if count == 0:
            trial["data"]["source_excerpt_status"] = "omitted_for_budget"
        wire = _fetch_projection_wire(payload, trial)
        if len(wire) <= budget:
            best = wire
            low = count + 1
        else:
            high = count - 1
    if best is None:
        # Under a very small budget omit evidence explicitly; never shorten the
        # authorization/decision or publish an untraceable fragment as evidence.
        omitted = deepcopy(candidate)
        omitted["data"].pop("source_excerpt", None)
        omitted["data"]["source_excerpt_status"] = "omitted_for_budget"
        wire = _fetch_projection_wire(payload, omitted)
        if len(wire) > budget:
            raise ValueError("Fetch identity/decision/temporal facts exceed projection budget")
        return wire
    return best


def _bounded_search_evidence(payload: dict[str, Any], budget: int) -> str:
    data = payload["data"]
    candidates = [dict(item) for item in data.get("citable_results", [])
                  if isinstance(item, dict) and isinstance(item.get("title"), str)
                  and item["title"] and isinstance(item.get("url"), str) and item["url"]]
    contract = data.get("search_contract") or {}
    eligibility = data.get("evidence_eligibility") or {}
    status = contract.get("candidate_status") or eligibility.get("candidate_status") or data.get("evidence_status")
    if status == "low_relevance" and not data.get("evidence_boundary"):
        candidates = []
    projected = {key: data[key] for key in (
        "access_event_id", "web_source_id", "execution_status", "execution_succeeded",
        "http_attempted", "reason", "requested_provider", "actual_provider",
        "acquisition_backend", "fallback_occurred", "evidence_status",
        "search_transport",
        "observation_boundary",
    ) if key in data}
    boundary = data.get("evidence_boundary")
    if isinstance(boundary, dict):
        projected["evidence_boundary"] = deepcopy(boundary)
        projected["evidence_counts"] = deepcopy(data["evidence_counts"])
        if data.get("search_transport"):
            projected["search_transport"] = {key: data["search_transport"][key] for key in
                ("backend_raw", "parsed", "candidate_projected") if key in data["search_transport"]}
        projected["lexical_diagnostic"] = {
            "status": (data.get("evidence_relevance") or {}).get("status"),
            "role": "diagnostic_only",
        }
        projected["temporal_facts"] = deepcopy(data.get("temporal_facts", {}))
        if data.get("publication_filter"):
            projected["publication_filter"] = deepcopy(data["publication_filter"])
    projected.update({
        "_tool_output_truncated": True,
        "search_query": _truncate_text(str(data.get("search_query") or ""), 180),
        "fallback_reason": _truncate_text(str(data.get("fallback_reason") or ""), 120),
        "search_contract": {
            "evidence_level": "search_results_only", "candidate_status": status,
            "page_evidence_requires_fetch": True,
            "citation_policy": "Only cite retained citable_results URLs; fetch before page-level claims.",
            **({"citation_scope": "search_result_only", "semantic_relevance": "unassessed",
                "constraints_satisfied": "not_established"} if boundary else {}),
        },
        "eligible_result_count": len(candidates),
    })
    reference = data.get("evidence_reference")
    if isinstance(reference, dict):
        projected["evidence_reference"] = {key: reference[key] for key in
            ("source_kind", "source_id", "source_event_id", "location") if key in reference}
    bounded = {**payload, "message": _truncate_text(str(payload.get("message") or ""), 160), "data": projected}
    # Drop descriptions before candidate quantity. Never truncate a retained title/URL pair.
    for count in range(min(3, len(candidates)), -1, -1):
        for snippet_chars in (600, 300, 180, 120, 60, 0):
            retained = []
            for item in candidates[:count]:
                candidate = {"title": item["title"], "url": item["url"]}
                if boundary:
                    candidate.update({key: item[key] for key in (
                        "source_id", "source_event_id", "citation_scope", "semantic_relevance",
                        "constraints_satisfied", "page_acquired",
                        "source_date_text", "source_date_kind", "source_date_anchor",
                        "url_resolution", "destination_identity") if key in item})
                if snippet_chars and item.get("snippet"):
                    candidate["snippet"] = str(item["snippet"])[:snippet_chars]
                if item.get("snippet"):
                    candidate["snippet_truncated"] = len(str(item["snippet"])) > snippet_chars
                retained.append(candidate)
            projected["citable_results"] = retained
            if boundary:
                projected["evidence_counts"]["visible"] = count
                if projected.get("search_transport"):
                    projected["search_transport"].update(model_visible=count,
                        visibility_basis="tool_response_projection")
                projected["evidence_counts"]["discovery_citable"] = count
            projected["citable_result_count"] = count
            projected["search_contract"]["citable_result_count"] = count
            projected["omitted_eligible_result_count"] = len(candidates) - count
            projected["recommended_next_action"] = "fetch_selected_candidate" if count else "revise_query"
            if boundary:
                bounded["message"] = (
                    f"Search executed via {projected.get('actual_provider')}; "
                    f"raw={projected['evidence_counts']['raw']}, "
                    f"retained={projected['evidence_counts']['retained']}, visible={count}. "
                    "Discovery only; page content and semantic support not established.")
            if candidates and not count:
                projected["projection_status"] = "identity_exceeds_budget"
                projected["recommended_next_action"] = "report_projection_limit"
                bounded["message"] = "Search executed, but no complete candidate identity fits the projection budget. No URL was supplied."
            text = json.dumps(bounded, ensure_ascii=False, default=str, separators=(",", ":"))
            if len(text) <= budget:
                return text
    raise ValueError("Search execution/provenance identity exceeds projection budget")


def _bounded_payload(payload: dict[str, Any], *, string_limit: int, list_limit: int) -> dict[str, Any]:
    bounded = _bound_value(payload, string_limit=string_limit, list_limit=list_limit)
    if isinstance(bounded, dict):
        data = bounded.get("data")
        if isinstance(data, dict):
            data["_tool_output_truncated"] = True
    return bounded if isinstance(bounded, dict) else dict(payload)


def _minimal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    minimal_data: dict[str, Any] = {"_tool_output_truncated": True}
    if isinstance(data, dict) and "temporal_facts" in data:
        minimal_data["temporal_facts"] = deepcopy(data["temporal_facts"])
    if isinstance(data, dict):
        for key in (
            "status",
            "execution_status",
            "execution_succeeded",
            "http_attempted",
            "reason",
            "failure_explanation",
            "validation_source", "policy_validation_passed", "observation_boundary",
            "evidence_status",
            "evidence_evaluation",
            "error_kind",
            "semantic_status",
            "retryable",
            "retry_instruction",
            "effective_state_id",
            "active_constraints",
            "proposed_action",
            "conflicts",
            "semantic_items",
            "capability",
            "tool",
            "access_status",
            "search_query",
            "search_results",
            "raw_search_result_count",
            "raw_search_result_domains",
            "candidate_evidence_results",
            "citable_results",
            "search_contract",
            "evidence_eligibility",
            "evidence_relevance",
            "requested_constraints",
            "requested_provider",
            "actual_provider",
            "acquisition_backend",
            "fallback_occurred",
            "fallback_reason",
            "effective_query",
            "search_provider",
            "constraint_application",
            "provider_constraint_support",
            "post_filtering",
            "url",
            "title",
            "error",
            "path", "handle", "content_ref", "section_index", "section_title",
            "sha256", "source_kind", "source_id", "source_event_id",
            "evidence_reference", "evidence_refs", "authorization",
            "access_event_id", "web_source_id",
        ):
            if key in data:
                minimal_data[key] = data[key] if key == "observation_boundary" or (key in IDENTITY_FIELDS and isinstance(data[key], str)) else \
                    _bound_value(data[key], string_limit=160, list_limit=5)
    result = {
        "ok": bool(payload.get("ok")),
        "capability": str(payload.get("capability") or ""),
        "tool": str(payload.get("tool") or ""),
        "status": str(payload.get("status") or ""),
        "message": _truncate_text(str(payload.get("message") or ""), 240),
        "data": minimal_data,
    }
    if "identity" in payload:
        result["identity"] = payload["identity"]
    return result


def _fallback_data(payload: dict[str, Any], budget: int) -> dict[str, Any]:
    data = payload.get("data")
    fallback: dict[str, Any] = {"_tool_output_truncated": True}
    if isinstance(data, dict) and "temporal_facts" in data:
        fallback["temporal_facts"] = deepcopy(data["temporal_facts"])
    if not isinstance(data, dict):
        return fallback
    for key in ("path", "handle", "content_ref", "section_index", "sha256", "source_kind",
                "source_id", "source_event_id", "evidence_reference", "evidence_refs"):
        if key in data:
            fallback[key] = data[key] if key in IDENTITY_FIELDS and isinstance(data[key], str) else \
                _bound_value(data[key], string_limit=80, list_limit=2)
    if data.get("execution_succeeded") is False:
        return {**fallback, "_tool_output_truncated": True, **{
            key: data[key] for key in (
                "execution_status", "execution_succeeded", "reason", "http_attempted",
                "requested_provider", "actual_provider", "fallback_occurred", "evidence_status",
                "acquisition_backend",
                "error_kind", "semantic_status", "retryable", "effective_state_id",
                "active_constraints", "authorization", "semantic_items",
                "validation_source", "policy_validation_passed", "observation_boundary",
            ) if key in data
        }, **({"error": _truncate_text(str(data["error"]), 160)} if data.get("error") else {})}
    for key in (
        "search_query",
        "search_provider",
        "requested_provider",
        "actual_provider",
        "acquisition_backend",
        "fallback_occurred",
        "fallback_reason",
        "raw_search_result_count",
        "raw_search_result_domains",
        "evidence_eligibility",
        "search_contract",
        "evidence_relevance",
        "citable_results",
        "error",
    ):
        if key in data:
            fallback[key] = _bound_value(data[key], string_limit=120, list_limit=3)
    text = json.dumps(fallback, ensure_ascii=False, default=str)
    if len(text) <= max(1, budget // 2):
        return fallback
    for key in ("raw_search_result_domains", "evidence_relevance", "citable_results"):
        fallback.pop(key, None)
        text = json.dumps(fallback, ensure_ascii=False, default=str)
        if len(text) <= max(1, budget // 2):
            return fallback
    return {
        **{key: fallback[key] for key in (
            "path", "handle", "content_ref", "section_index", "sha256", "source_kind",
            "source_id", "source_event_id", "evidence_reference", "evidence_refs",
        ) if key in fallback},
        "_tool_output_truncated": True,
        "search_provider": str(data.get("search_provider") or ""),
        "requested_provider": data.get("requested_provider"),
        "actual_provider": data.get("actual_provider"),
        "acquisition_backend": data.get("acquisition_backend"),
        "fallback_occurred": bool(data.get("fallback_occurred")),
        "fallback_reason": str(data.get("fallback_reason") or ""),
        "evidence_eligibility": _bound_value(data.get("evidence_eligibility") or {}, string_limit=80, list_limit=2),
        "search_contract": _bound_value(data.get("search_contract") or {}, string_limit=80, list_limit=2),
    }


def _bound_value(value: Any, *, string_limit: int, list_limit: int) -> Any:
    if isinstance(value, str):
        return _truncate_text(value, string_limit)
    if isinstance(value, list):
        bounded_items = [_bound_value(item, string_limit=string_limit, list_limit=list_limit) for item in value[:list_limit]]
        if len(value) > list_limit:
            bounded_items.append({"_truncated_items": len(value) - list_limit})
        return bounded_items
    if isinstance(value, tuple):
        return [_bound_value(item, string_limit=string_limit, list_limit=list_limit) for item in value[:list_limit]]
    if isinstance(value, dict):
        return {
            str(key): item if key == "observation_boundary" or (key in IDENTITY_FIELDS and isinstance(item, str)) else
            _bound_value(item, string_limit=string_limit, list_limit=list_limit)
            for key, item in value.items()
        }
    return value


def _truncate_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    suffix = "\n...[field truncated]"
    keep = max(0, max_chars - len(suffix))
    return value[:keep] + suffix

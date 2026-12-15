from __future__ import annotations

from copy import deepcopy
import http.client
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .provider_history import (
    project_provider_history, HistoryProjectionBudgetError, HistoryProjectionBindingError,
)
from .request_audit import RequestAudit
from .native_context import NativeContextIndex
from .harmony_stream import HarmonyReasoningProof


class ContextBudgetError(ValueError):
    """Required Host facts cannot fit the configured recovery-byte budget."""


HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
})


class _SSEDispatchTracker:
    """Incremental SSE response_id / immutable first-terminal-event tracker for v3 audit joins (P1-1 / P1-R2-1)."""

    _TERMINAL_TYPES = frozenset({"response.completed", "response.failed", "response.incomplete", "error"})

    def __init__(self, *, harmony: bool = False) -> None:
        self._reasoning_proof = HarmonyReasoningProof() if harmony else None
        self._buf = bytearray()
        self.upstream_response_id: str | None = None
        self._seen_response_ids: set[str] = set()
        self._first_terminal_type: str | None = None
        self._protocol_error: str | None = None
        self._terminal_sse: str | None = None

    def feed(self, chunk: bytes) -> None:
        self._buf.extend(chunk)
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(self._buf[:nl]).decode("utf-8", errors="replace").strip()
            del self._buf[: nl + 1]
            self._parse_line(line)

    def finish(self) -> None:
        if self._buf:
            line = bytes(self._buf).decode("utf-8", errors="replace").strip()
            self._buf.clear()
            self._parse_line(line)
        if self._protocol_error in ("sse_response_id_mismatch", "sse_nesting_depth_exceeded"):
            self.upstream_response_id = None

    def _record_rid(self, rid: object) -> None:
        if isinstance(rid, str) and rid:
            self._seen_response_ids.add(rid)
            if len(self._seen_response_ids) > 1:
                self._protocol_error = self._protocol_error or "sse_response_id_mismatch"
                self.upstream_response_id = None
            elif self._protocol_error is None:
                self.upstream_response_id = rid

    def _collect_nested_rids(self, root: object) -> None:
        stack: list[tuple[object, int]] = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if depth > 24:
                self._protocol_error = self._protocol_error or "sse_nesting_depth_exceeded"
                self.upstream_response_id = None
                return
            if isinstance(node, dict):
                self._record_rid(node.get("response_id"))
                resp_n = node.get("response")
                if isinstance(resp_n, dict):
                    self._record_rid(resp_n.get("id"))
                    self._record_rid(resp_n.get("response_id"))
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append((v, depth + 1))
            elif isinstance(node, list):
                for el in node:
                    if isinstance(el, (dict, list)):
                        stack.append((el, depth + 1))

    def _parse_line(self, line: str) -> None:
        if not line.startswith("data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            return
        try:
            ev = json.loads(payload)
        except ValueError:
            self._protocol_error = self._protocol_error or (
                "sse_event_after_completed" if self._first_terminal_type is not None else "sse_malformed_json"
            )
            return
        if not isinstance(ev, dict):
            self._protocol_error = self._protocol_error or (
                "sse_event_after_completed" if self._first_terminal_type is not None else "sse_malformed_json"
            )
            return
        ev_type = ev.get("type")
        # First-terminal-event latch: immutable! Reject any conflicting or trailing event.
        if self._first_terminal_type is not None:
            if ev_type in self._TERMINAL_TYPES:
                self._protocol_error = self._protocol_error or "sse_conflicting_terminal_event"
            else:
                self._protocol_error = self._protocol_error or "sse_event_after_completed"
            return

        self._collect_nested_rids(ev)
        if self._reasoning_proof is not None:
            ev = self._reasoning_proof.observe(ev)
        resp = ev.get("response") if isinstance(ev.get("response"), dict) else None
        if ev_type == "response.completed":
            self._first_terminal_type = "response.completed"
            if resp is None or not isinstance(resp.get("id"), str) or not resp["id"]:
                self._protocol_error = self._protocol_error or "sse_missing_completed_response_id"
                self._terminal_sse = "incomplete"
                return
            out_items = resp.get("output")
            if not isinstance(out_items, list) or len(out_items) == 0:
                self._protocol_error = self._protocol_error or "sse_incomplete_output_item"
            else:
                for out_item in out_items:
                    if not isinstance(out_item, dict):
                        self._protocol_error = self._protocol_error or "sse_incomplete_output_item"
                        continue
                    if out_item.get("type") == "message" and out_item.get("role") == "assistant":
                        if out_item.get("status") != "completed":
                            self._protocol_error = self._protocol_error or "sse_incomplete_output_item"
                    elif "status" in out_item and out_item.get("status") != "completed":
                        self._protocol_error = self._protocol_error or "sse_incomplete_output_item"
            if self._seen_response_ids != {resp["id"]}:
                self._protocol_error = self._protocol_error or "sse_response_id_mismatch"
                self.upstream_response_id = None
            if (
                self._protocol_error is None
                and resp.get("status") == "completed"
                and resp.get("incomplete_details") is None
            ):
                self._terminal_sse = "completed"
            else:
                self._terminal_sse = "incomplete"
        elif ev_type == "response.incomplete":
            self._first_terminal_type = "response.incomplete"
            self._terminal_sse = "incomplete"
        elif ev_type in ("response.failed", "error"):
            self._first_terminal_type = str(ev_type)
            self._terminal_sse = "failed"

    def terminal_status(self, *, transport_error: str | None, upstream_eof: bool, response_status: int | None) -> str:
        self.finish()
        if transport_error is not None:
            return f"transport_error:{transport_error}"
        if response_status is None:
            return "no_response"
        if response_status < 200 or response_status >= 300:
            return f"http_error:{response_status}"
        if self._protocol_error is not None:
            return self._protocol_error
        if self._terminal_sse is not None:
            return self._terminal_sse
        return "truncated_or_timeout" if not upstream_eof else "missing_terminal_sse_event"


def _without_native_questions(request):
    """Harmony 0.26 cannot route Codex 0.177's namespaced native question."""
    tools = request.get("tools") or []
    kept = [t for t in tools if not (
        t.get("type") == "namespace" and t.get("name") == "message_user"
        and [child.get("name") for child in t.get("tools", [])] == ["request_user_input"]
    )]
    if len(kept) == len(tools):
        return request, ()
    return dict(request, tools=kept), ({
        "decision": "omit_unsupported_message_user_namespace",
        "turn_id": "", "call_id": "", "item_id": "",
        "creates_execution_or_authorization": False,
    },)


class ProviderHistoryBridge:
    """Loopback Responses transport; only outgoing history copies are projected."""

    def __init__(
        self, upstream_url: str, *, journal_path: Path, timeout: float | None = 420,
        raw_events_path: Path | None = None,
        audit_path: Path | None = None,
        max_recovery_bytes: int = 24000,
        stream_observer: Any = None,
    ) -> None:
        parsed = urlsplit(upstream_url)
        if (
            parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or not parsed.port or parsed.port == 8001 or parsed.username
            or parsed.password or parsed.path.rstrip("/") or parsed.query or parsed.fragment
        ):
            raise ValueError("History bridge requires a loopback diagnostic HTTP endpoint, not 8001.")
        self.host, self.port = parsed.hostname, parsed.port
        self.timeout = timeout
        self.journal_path = Path(journal_path)
        self.raw_events_path = raw_events_path
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._journal: Any = None
        self.request_count = 0
        self.projected_count = 0
        self.audit = RequestAudit(audit_path) if audit_path is not None else None
        self.audit_errors = 0
        self.stream_observer = stream_observer
        self.omit_native_questions = False
        self.stream_observer_errors = 0
        self._runtime_context: dict[str, Any] | None = None
        self._restored_context_local = threading.local()
        self._native_context: NativeContextIndex | None = None
        self._context_required = False
        if max_recovery_bytes <= 0:
            raise ValueError("Recovery byte budget must be positive")
        self.max_recovery_bytes = max_recovery_bytes
        self._compaction_turn_id: str | None = None

    def _observe_stream(self, stage, identity, chunk=None, **metadata):
        # Opt-in diagnostics only. Neither a return value nor an observer failure
        # can replace response bytes, inference outcomes or execution decisions.
        if self.stream_observer is None or identity is None:
            return
        try:
            self.stream_observer(stage, identity, chunk, metadata)
        except Exception:
            self.stream_observer_errors += 1

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("History bridge is not started")
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self._forward()

            def do_POST(self) -> None:
                self._forward()

            def _forward(self) -> None:
                # Manual inference can take an unknown time, but establishing a
                # loopback transport still needs a bounded failure check.
                connection = http.client.HTTPConnection(
                    owner.host, owner.port, timeout=10 if owner.timeout is None else owner.timeout)
                headers_sent = False
                audit_id = None
                response_status = None
                received = 0
                forwarded_bytes = 0
                upstream_eof = False
                expected_body_bytes = None
                transport_error = None
                dispatch_meta = None
                sse_tracker = None
                original_body = b""
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0 or length > 32 * 1024 * 1024:
                        self.send_error(413)
                        return
                    if self.headers.get("Transfer-Encoding"):
                        self.send_error(400, "Chunked request bodies are not supported")
                        return
                    body = self.rfile.read(length) if length else None
                    headers = {
                        key: value for key, value in self.headers.items()
                        if key.lower() not in HOP_HEADERS
                    }
                    dispatched_via_fence = False
                    if body and self.path.split("?", 1)[0] in {
                        "/v1/responses", "/v1/responses/compact",
                    }:
                        original_body = body
                        request = json.loads(body)
                        if not isinstance(request, dict):
                            self.send_error(400, "Responses request must be an object")
                            return
                        dispatch_hook = getattr(owner, "dispatch_with_commit_fence", None)
                        if callable(dispatch_hook) and getattr(owner, "goal_protocol_version", 2) == 3:
                            try:
                                audit_id, dispatch_meta = dispatch_hook(
                                    request=request,
                                    original_body=original_body,
                                    compact=(self.path.split("?", 1)[0] == "/v1/responses/compact"),
                                    command=self.command,
                                    path=self.path,
                                    headers=headers,
                                    thread_id_header=self.headers.get("thread-id", ""),
                                    connection=connection,
                                    project_fn=project_provider_history,
                                    omit_native_questions_fn=(_without_native_questions if owner.omit_native_questions else None),
                                )
                                sse_tracker = _SSEDispatchTracker(harmony=getattr(owner, "harmony_v3", False))
                                dispatched_via_fence = True
                            except BaseException as fence_exc:
                                rec_aid = getattr(fence_exc, "uaea_v3_audit_id", None)
                                rec_meta = getattr(fence_exc, "uaea_v3_dispatch_meta", None)
                                if rec_aid is not None and audit_id is None:
                                    audit_id = rec_aid
                                if rec_meta is not None and dispatch_meta is None:
                                    dispatch_meta = rec_meta
                                    if sse_tracker is None:
                                        sse_tracker = _SSEDispatchTracker()
                                raise
                        else:
                            projection = project_provider_history(request, max_goal_history_bytes=owner.max_recovery_bytes)
                            projected, compatibility = projection.request, ()
                            if owner.omit_native_questions:
                                projected, compatibility = _without_native_questions(projected)
                            forwarded, restoration = owner.restore_runtime_context(
                                projected, compact=self.path.split("?", 1)[0] == "/v1/responses/compact")
                            decisions = projection.decisions + compatibility + tuple(restoration)
                            if decisions or forwarded != request:
                                body = json.dumps(forwarded, ensure_ascii=False).encode("utf-8")
                            sequence = owner._record(decisions, self.headers.get("thread-id", ""))
                            if owner.audit is not None:
                                audit_id = owner.audit.request(
                                    original_body, body, path=self.path, sequence=sequence,
                                    decisions=decisions)
                    if not dispatched_via_fence:
                        connection.request(self.command, self.path, body=body, headers=headers)
                    if owner.timeout is None and connection.sock is not None:
                        connection.sock.settimeout(None)
                    response = connection.getresponse()
                    response_status = response.status
                    expected_body_bytes = response.length
                    if owner.audit is not None and audit_id is not None:
                        try:
                            owner.audit.response_started(audit_id, response_status)
                        except OSError:
                            owner.audit_errors += 1
                    self.send_response(response.status)
                    for key, value in response.getheaders():
                        if key.lower() not in HOP_HEADERS:
                            self.send_header(key, value)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    headers_sent = True
                    # HTTPResponse.read1 preserves incremental SSE delivery.
                    while chunk := response.read1(65536):
                        received += len(chunk)
                        if sse_tracker is not None:
                            sse_tracker.feed(chunk)
                        owner._observe_stream('upstream', audit_id, chunk)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        forwarded_bytes += len(chunk)
                        owner._observe_stream('downstream', audit_id, chunk)
                    upstream_eof = True
                    # read1() can return b"" on a truncated fixed-length body.
                    # A physical EOF is not proof that HTTP framing completed.
                    if expected_body_bytes is not None and received != expected_body_bytes:
                        raise http.client.IncompleteRead(b"", expected_body_bytes - received)
                except HistoryProjectionBindingError:
                    if owner.audit is not None:
                        owner.audit.write({"schema": "uaea.model_http_audit.v1",
                            "event": "request_blocked", "reason": "goal_history_identity_conflict",
                            "upstream_forwarded": False, "task_retained": True,
                            "original_bytes_sha256": hashlib.sha256(original_body).hexdigest()})
                    transport_error = "HistoryProjectionBindingError"
                    error = json.dumps({"error": {"type": "uaea_history_identity_conflict",
                        "code": 400, "message": "Conflicting Goal call/receipt identity; request not forwarded. Task retained."}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error)))
                    self.end_headers()
                    self.wfile.write(error)
                except (ContextBudgetError, HistoryProjectionBudgetError) as budget_error:
                    if owner.audit is not None:
                        owner.audit.write({"schema": "uaea.model_http_audit.v1",
                            "event": "request_blocked", "reason": ("goal_failure_history_over_budget" if isinstance(budget_error, HistoryProjectionBudgetError)
                                       else "required_host_context_over_budget"),
                            "upstream_forwarded": False, "task_retained": True,
                            "original_bytes_sha256": hashlib.sha256(original_body).hexdigest()})
                    transport_error = "ContextBudgetError"
                    if not headers_sent:
                        error = json.dumps({"error": {"type": "uaea_context_budget_exceeded",
                            "code": 413, "param": "host_context_bytes",
                            "message": "Required Host/history facts exceed byte budget; request not forwarded. Task retained."}}).encode()
                        self.send_response(413)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                except ConnectionRefusedError as exc:
                    # Nothing was accepted by the loopback provider. Treat this
                    # as an unavailable service, not a retryable inference or
                    # authorization failure; the Host retains task/receipts.
                    transport_error = type(exc).__name__
                    if not headers_sent:
                        error = json.dumps({"error": {
                            "type": "uaea_provider_unavailable", "code": "provider_connection_refused",
                            "message": "Local model service is not listening. Task and observations remain retained. "
                                       "Restart the service explicitly before continuing; no automatic service reload.",
                            "retryable": False, "workflow_completed": False,
                        }}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                except (BrokenPipeError, ConnectionResetError) as exc:
                    transport_error = type(exc).__name__
                except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                    if getattr(exc, "uaea_v3_dispatch_blocked", False):
                        block_code = str(getattr(exc, "code", "V3_DISPATCH_BLOCKED"))
                        if owner.audit is not None:
                            owner.audit.write({
                                "schema": "uaea.model_http_audit.v1",
                                "event": "request_blocked",
                                "protocol_version": 3,
                                "reason": block_code,
                                "detail": str(exc),
                                "upstream_forwarded": False,
                                "task_retained": True,
                                "original_bytes_sha256": hashlib.sha256(original_body).hexdigest(),
                            })
                        transport_error = block_code
                        if not headers_sent:
                            error = json.dumps({"error": {
                                "type": "uaea_v3_dispatch_blocked",
                                "code": block_code,
                                "message": str(exc),
                            }}, ensure_ascii=False).encode("utf-8")
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(error)))
                            self.end_headers()
                            self.wfile.write(error)
                    else:
                        transport_error = type(exc).__name__
                        if not headers_sent:
                            self.send_error(502, "Local provider transport failed")
                finally:
                    if audit_id is not None:
                        try:
                            owner.audit.response(audit_id, status=response_status,
                                                 bytes_received=received, error=transport_error,
                                                 upstream_eof=upstream_eof, bytes_forwarded=forwarded_bytes,
                                                 expected_body_bytes=expected_body_bytes)
                        except OSError:
                            # A response audit failure cannot cause a second model/tool execution.
                            owner.audit_errors += 1
                    if dispatch_meta is not None:
                        term_status = (
                            sse_tracker.terminal_status(
                                transport_error=transport_error,
                                upstream_eof=upstream_eof,
                                response_status=response_status,
                            )
                            if sse_tracker is not None
                            else "unknown"
                        )
                        up_resp_id = sse_tracker.upstream_response_id if sse_tracker is not None else None
                        wire_write_state = str(dispatch_meta.get("wire_write_state", "unknown"))
                        if wire_write_state not in ("not_sent", "written", "unknown"):
                            wire_write_state = "unknown"
                        response_received = isinstance(response_status, int)
                        complete_delivery = (
                            wire_write_state == "written"
                            and response_status == 200
                            and transport_error is None
                            and upstream_eof is True
                            and term_status == "completed"
                        )
                        if wire_write_state == "not_sent":
                            delivery_status = "TRANSPORT_FAILED_AFTER_PREPARED"
                        elif wire_write_state == "unknown":
                            delivery_status = "TRANSPORT_WRITE_UNKNOWN"
                        else:
                            delivery_status = (
                                "DELIVERED"
                                if complete_delivery
                                else ("WRITTEN_NO_RESPONSE" if not response_received else "TRANSPORT_INCOMPLETE")
                            )
                        if owner.audit is not None:
                            try:
                                owner.audit.write({
                                    "schema": "uaea.model_http_audit.v1",
                                    "event": "v3_dispatch_completion_join",
                                    "protocol_version": 3,
                                    "request_id": audit_id,
                                    "outbound_dispatch_id": dispatch_meta["outbound_dispatch_id"],
                                    "forwarded_bytes_sha256": dispatch_meta["forwarded_bytes_sha256"],
                                    "linearized_commit_seq": dispatch_meta["linearized_commit_seq"],
                                    "upstream_response_id": up_resp_id,
                                    "terminal_sse_status": term_status,
                                    "http_status": response_status,
                                    "transport_error": transport_error,
                                    "wire_write_state": wire_write_state,
                                    "response_received": response_received,
                                    "complete_delivery": complete_delivery,
                                    "delivery_status": delivery_status,
                                })
                            except OSError:
                                owner.audit_errors += 1
                        fin_hook = getattr(owner, "finalize_v3_dispatch_proof", None)
                        if callable(fin_hook):
                            try:
                                fin_hook(
                                    dispatch_meta,
                                    upstream_response_id=up_resp_id,
                                    terminal_sse_status=term_status,
                                    http_status=response_status,
                                    transport_error=transport_error,
                                    wire_write_state=wire_write_state,
                                    response_received=response_received,
                                    complete_delivery=complete_delivery,
                                )
                            except Exception:
                                pass
                    owner._observe_stream('finished', audit_id,
                                          upstream_eof=upstream_eof,
                                          bytes_received=received,
                                          bytes_forwarded=forwarded_bytes,
                                          transport_error=transport_error,
                                          expected_body_bytes=expected_body_bytes)
                    self.close_connection = True
                    connection.close()

        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        self._journal = self.journal_path.open("a", encoding="utf-8")
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def invalidate_runtime_context(self) -> None:
        with self._lock:
            self._context_required = True
            self._runtime_context = None

    def bind_thread_rollout(self, thread_id: str, rollout: str | None, home: Path) -> None:
        """Bind identities to the Native reply and the selected private session store."""
        path = Path(rollout).resolve() if rollout else None
        root = Path(home).resolve()
        if path and not any(path.is_relative_to(root / part) for part in ("sessions", "archived_sessions")):
            raise ValueError("Native rollout outside the bound Codex home")
        with self._lock:
            self._native_context = NativeContextIndex(path, thread_id)

    def set_runtime_context(self, context: dict[str, Any], *, thread_id: str, input_id: str) -> None:
        """Publish an immutable host snapshot; never obtain state from model messages."""
        with self._lock:
            self._context_required = True
            try:
                if not thread_id or not input_id:
                    raise ValueError("Host context identity missing")
                block = context.get("uaea.semantic_state_projection", {})
                if block.get("kind") != "application":
                    raise ValueError("Host state projection missing")
                projection = json.loads(block["value"])
                if not projection.get("task_id") or not projection.get("effective_state_id"):
                    raise ValueError("Host state scope/version missing")
                for block in context.values():
                    if block.get("kind") not in {"application", "untrusted"} or not isinstance(block.get("value"), str):
                        raise ValueError("Invalid host context block")
                # Keep authoritative facts outside the model window. The serialized
                # transport copy is bounded in restore_runtime_context; rejecting here
                # would discard the snapshot after a successful tool execution.
                snapshot = deepcopy({
                    "blocks": context, "thread_id": thread_id, "input_id": input_id,
                    "context_sha256": hashlib.sha256(json.dumps(
                        context, sort_keys=True, ensure_ascii=False).encode()).hexdigest()})
            except BaseException:
                self._runtime_context = None
                raise
            self._runtime_context = snapshot

    def set_compaction(self, turn_id: str, active: bool) -> None:
        """Host lifecycle signal only; never infer compaction from model prose."""
        if not turn_id:
            raise ValueError("Compaction identity required")
        with self._lock:
            if active:
                self._compaction_turn_id = turn_id
            elif self._compaction_turn_id == turn_id:
                self._compaction_turn_id = None

    _PROVENANCE_ONLY_USER_HOST_KEYS = (
        "uaea.runtime_facts.time",
        "uaea.evidence_provenance",
        "uaea.semantic_state_projection",
    )

    @staticmethod
    def _without_host_blocks(request, blocks, native_index=None):
        labels = {key if value["kind"] == "application" else "external_"+key:
                  "developer" if value["kind"] == "application" else "user"
                  for key, value in blocks.items()}
        # A new Workflow with no acquired sources intentionally publishes no
        # directory. Its previous Workflow's owned directory must still expire.
        labels.setdefault("external_uaea.recovery_source_index", "user")
        if native_index:
            # Even after Goal has been disabled, an older Host view may be present.
            for key in ("uaea.goal_hypotheses", "uaea.retained_user_requests", "uaea.semantic_interpretations"):
                labels.setdefault("external_" + key, "user")
        # CF3 mutable Host blocks emitted as role="user" MUST ONLY be stripped when
        # authoritative Host provenance is proven via native_index. Never strip an
        # unknown-provenance role="user" message merely by XML/JSON shape.
        provenance_only_user_keys = set(ProviderHistoryBridge._PROVENANCE_ONLY_USER_HOST_KEYS)
        result = deepcopy(request)
        removed = 0
        for field in ("input", "previous_input_messages"):
            items = result.get(field)
            if not isinstance(items, list):
                continue
            retained = []
            for item in items:
                if (not isinstance(item, dict) or item.get("type", "message") != "message"
                        or not isinstance(item.get("content"), list)):
                    retained.append(item)
                    continue
                content = []
                for part in item["content"]:
                    value = part.get("text") if isinstance(part, dict) else None
                    text = value.strip() if isinstance(value, str) else ""
                    owned = any(item.get("role") == role
                        and text.startswith("<"+label+">") and text.endswith("</"+label+">")
                        # A complete single envelope only; never strip quoted source text.
                        and text.count("<"+label+">") == 1
                        and (native_index is None or
                             native_index.xml_source(item, label.removeprefix("external_")) == "host")
                        for label, role in labels.items())
                    if not owned and item.get("role") == "user" and native_index is not None:
                        owned = any(
                            text.startswith("<"+key+">") and text.endswith("</"+key+">")
                            and text.count("<"+key+">") == 1
                            and native_index.xml_source(item, key) == "host"
                            for key in provenance_only_user_keys
                        )
                    if owned:
                        removed += 1
                    else:
                        content.append(part)
                if content or not item["content"]:
                    retained.append({**item, "content": content})
            result[field] = retained
        return result, removed

    @staticmethod
    def _render_blocks(blocks):
        return [{"role": "developer" if block["kind"] == "application" else "user",
                 "content": [{"type": "input_text", "text":
                    "<"+(key if block["kind"] == "application" else "external_"+key)+">\n"+
                    block["value"]+"\n</"+(key if block["kind"] == "application" else "external_"+key)+">"}]}
                for key, block in blocks.items()]

    def _bounded_blocks(self, original):
        blocks = deepcopy(original)
        omitted = []
        def size():
            return len(json.dumps(self._render_blocks(blocks), ensure_ascii=False).encode())
        # Tier 1: non-authoritative historical background interpretation metadata.
        if size() > self.max_recovery_bytes and "uaea.semantic_interpretations" in blocks:
            key = "uaea.semantic_interpretations"
            payload = json.loads(blocks[key]["value"])
            if isinstance(payload, dict) and "background" in payload:
                payload.pop("background")
                payload["background_omitted_for_budget"] = True
                blocks[key]["value"] = json.dumps(payload, ensure_ascii=False)
                omitted.append(key+".background")
        # Tier 2: transport-only sliding-window trim on retained_user_requests.
        # retained_request_view() orders requests as [latest, initial, older...,
        # most recent prior]; keep reqs[0] (latest) and reqs[1] (initial) and drop
        # the oldest intermediate (index 2) first, so the window stays adjacent to
        # the latest input. Host workflow state is never mutated.
        key = "uaea.retained_user_requests"
        if size() > self.max_recovery_bytes and key in blocks:
            retained = json.loads(blocks[key]["value"])
            if isinstance(retained, dict) and isinstance(retained.get("requests"), list):
                reqs = retained["requests"]
                trimmed = 0
                while len(reqs) > 2 and size() > self.max_recovery_bytes:
                    reqs.pop(2)
                    trimmed += 1
                    retained["omitted_count"] = int(retained.get("omitted_count", 0)) + 1
                    retained["trimmed_for_budget"] = True
                    blocks[key]["value"] = json.dumps(retained, ensure_ascii=False)
                if len(reqs) == 2 and size() > self.max_recovery_bytes:
                    reqs.pop(-1)
                    trimmed += 1
                    retained["omitted_count"] = int(retained.get("omitted_count", 0)) + 1
                    retained["trimmed_for_budget"] = True
                    blocks[key]["value"] = json.dumps(retained, ensure_ascii=False)
                if trimmed:
                    omitted.append(key + ".requests:" + str(trimmed))
        # Tier 3: lookup hints are lower priority than actual recent evidence.
        # Omit whole identities before shortening source text; never silently cut IDs.
        key = "uaea.recovery_source_index"
        if size() > self.max_recovery_bytes and key in blocks:
            index = json.loads(blocks[key]["value"])
            while index["entries"] and size() > self.max_recovery_bytes:
                index["entries"].pop()
                index["omitted_sources"] += 1
                blocks[key]["value"] = json.dumps(index, ensure_ascii=False)
            omitted.append(key + ".entries:" + str(index["omitted_sources"]))
            if size() > self.max_recovery_bytes:
                blocks.pop(key)
                omitted.append(key)
        # Tier 4: shorten recent recovery_sources text excerpts while preserving source identities.
        if size() > self.max_recovery_bytes and "uaea.recovery_sources" in blocks:
            for limit in (160, 0):
                sources = json.loads(blocks["uaea.recovery_sources"]["value"])
                src_list = (
                    sources if isinstance(sources, list)
                    else (sources.get("sources") if isinstance(sources, dict) and isinstance(sources.get("sources"), list) else None)
                )
                if not isinstance(src_list, list):
                    break
                for source in src_list:
                    if not isinstance(source, dict):
                        continue
                    text = source.get("text", "")
                    source["text"] = text[:limit]
                    source["text_sha256"] = hashlib.sha256(source["text"].encode()).hexdigest()
                    source["supplied_chars"] = len(source["text"])
                    if "start_char" in source and "extracted_text_chars" in source:
                        end = source["start_char"] + len(source["text"])
                        total = source["extracted_text_chars"]
                        source.update(end_char=end, has_more=end < total,
                                      next_start_char=end if end < total else None)
                    # historical_supply describes past results, not this recovery slice.
                    source["truncated_for_budget"] = True
                    source["excerpt_omitted_for_budget"] = not bool(source["text"])
                blocks["uaea.recovery_sources"]["value"] = json.dumps(sources, ensure_ascii=False)
                omitted.append("uaea.recovery_sources.text:"+str(limit))
                if size() <= self.max_recovery_bytes:
                    break
        # Tier 4b: trim remaining volatile tail blocks BEFORE touching Token-0 static head runtime_facts
        # so prefix-cache stability is preserved under high web-tool recovery load.
        if size() > self.max_recovery_bytes and "uaea.recovery_sources" in blocks:
            sources = json.loads(blocks["uaea.recovery_sources"]["value"])
            src_list = (
                sources if isinstance(sources, list)
                else (sources.get("sources") if isinstance(sources, dict) and isinstance(sources.get("sources"), list) else None)
            )
            if isinstance(src_list, list) and len(src_list) > 1:
                dropped_entries = 0
                while len(src_list) > 1 and size() > self.max_recovery_bytes:
                    src_list.pop()
                    dropped_entries += 1
                    blocks["uaea.recovery_sources"]["value"] = json.dumps(sources, ensure_ascii=False)
                if dropped_entries:
                    omitted.append("uaea.recovery_sources.entries:" + str(dropped_entries))
        if size() > self.max_recovery_bytes and "uaea.semantic_interpretations" in blocks:
            blocks.pop("uaea.semantic_interpretations")
            omitted.append("uaea.semantic_interpretations")
        # Tier 5: explanatory runtime_facts blocks are last-resort fallback only,
        # so historical accumulators never crowd out execution contracts under 24 KB.
        if size() > self.max_recovery_bytes:
            for key in ("uaea.runtime_facts.model", "uaea.runtime_facts.web_limits",
                        "uaea.runtime_facts.capabilities", "uaea.runtime_facts.interaction",
                        "uaea.runtime_facts.filesystem", "uaea.runtime_facts.execution"):
                if key in blocks:
                    blocks.pop(key);omitted.append(key)
                if size() <= self.max_recovery_bytes:
                    break
        if size() > self.max_recovery_bytes:
            raise ContextBudgetError("Required current request/constraints/source facts exceed recovery budget")
        return blocks, omitted, size()

    def restore_runtime_context(self, request: dict[str, Any], *, compact=False):
        """Replace stale projections, never append an unbounded second Host copy."""
        with self._lock:
            state = deepcopy(self._runtime_context)
            native = self._native_context
            required = self._context_required
            compaction = compact or self._compaction_turn_id is not None
        self._restored_context_local.snapshot = state
        if state is None:
            if required:
                raise ValueError("Required Host context unavailable; refusing to forward")
            return request, []
        if not isinstance(request.get("input"), list):
            raise ValueError("Recovery requires explicit Responses input messages")
        if native and native.thread_id != state["thread_id"]:
            raise ValueError("Native rollout and Host snapshot refer to different Threads")
        index = native or NativeContextIndex(None, state["thread_id"])
        normalized, bindings = index.normalize(request, state["blocks"])
        restored, removed = self._without_host_blocks(normalized, state["blocks"], native)
        goal_index = None
        goal_hash = None
        if compaction:
            # The immutable Host retains authority/receipts outside the model
            # summary. Reinject them on the next ordinary model request.
            blocks, omitted, supplied_bytes = {}, [], 0
        else:
            blocks, omitted, supplied_bytes = self._bounded_blocks(state["blocks"])
            if "uaea.goal_hypotheses" in blocks:
                goal_index = len(restored["input"]) + list(blocks).index("uaea.goal_hypotheses")
                goal_hash = hashlib.sha256(blocks["uaea.goal_hypotheses"]["value"].encode()).hexdigest()
            restored["input"].extend(self._render_blocks(blocks))
        if restored == request and not compaction and not bindings:
            return request, []
        expected = json.loads(state["blocks"]["uaea.semantic_state_projection"]["value"])
        return restored, [{
            "kind": "host_context_deferred_for_compaction" if compaction else "host_context_restored",
            "reason": "compaction_host_state_retained_out_of_band" if compaction else "host_context_normalized",
            "thread_id": state["thread_id"], "input_id": state["input_id"],
            "task_id": expected["task_id"], "effective_state_id": expected["effective_state_id"],
            "host_context_sha256": state["context_sha256"],
            "block_keys": list(blocks), "source": "published_host_snapshot",
            "removed_host_blocks": removed, "native_context_bindings": bindings,
            "current_goal_index": goal_index, "goal_value_sha256": goal_hash, "omitted_fields": omitted,
            "recovery_bytes": supplied_bytes, "recovery_byte_limit": self.max_recovery_bytes,
            "token_count": "not_measured; byte budget is not model token count",
            "turn_id": "", "call_id": "", "item_id": "",
            "creates_execution_or_authorization": False,
        }]

    def _record(self, decisions: tuple[dict[str, Any], ...], thread_id: str) -> None:
        with self._lock:
            self.request_count += 1
            self.projected_count += len(decisions)
            if self._journal is not None:
                for decision in decisions:
                    self._journal.write(json.dumps({
                        "provider_request_sequence": self.request_count,
                        "thread_id": thread_id,
                        "source": "uaea.provider_history_projection",
                        "raw_event_reference": {
                            "path": str(self.raw_events_path) if self.raw_events_path else None,
                            "thread_id": thread_id, "turn_id": decision["turn_id"],
                            "call_id": decision["call_id"], "item_id": decision["item_id"],
                        },
                        **decision,
                    }, ensure_ascii=False) + "\n")
                self._journal.flush()
            return self.request_count

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._journal is not None:
            self._journal.close()
            self._journal = None

    def __enter__(self) -> "ProviderHistoryBridge":
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

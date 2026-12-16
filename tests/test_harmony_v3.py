from copy import deepcopy
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from harness.harmony_stream import HarmonyReasoningProof
from harness.responses_bridge import _SSEDispatchTracker
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rtx5090d_repl import MODEL, V3_OUTPUT_TOKENS, V3_WORKING_MEMORY_MODE, harmony_v3_transport
from research.goal_v3 import sidecar_v3
from research.goal_v3.auth_commit import HostAuthRegistry, ProfileCommitCoordinator
from research.goal_v3.projection_v3 import (
    authoritative_committed_view, build_and_admit_working_memory_tier0, verify_outbound_projection_h8,
)
from research.goal_v3.protocol import AliasSnapshot, validate_sse_completion, validate_v3_proposal


def stream(answer_text="{}"):
    response = dict(id="r1", model=MODEL, status="in_progress")
    part = dict(type="reasoning_text", text="x")
    reason = dict(type="reasoning", id="msg_a", content=[part], status="completed")
    ref = dict(output_index=0, item_id="msg_a", content_index=0)
    answer = dict(type="message", id="msg_c", role="assistant", status="completed",
                  content=[dict(type="output_text", text=answer_text)])
    events = [
        dict(type="created", response=response),
        dict(type="in_progress", response=response),
        dict(type="output_item.added", output_index=0, item=dict(reason, status="in_progress", content=[])),
        dict(type="reasoning_part.added", **ref, part=dict(part, text="")),
        dict(type="reasoning_text.delta", **ref, delta="x"),
        dict(type="reasoning_text.done", **ref, text="x"),
        dict(type="reasoning_part.done", **ref, part=part),
        dict(type="output_item.done", output_index=0, item=reason),
        dict(type="output_item.added", output_index=1, item=dict(answer, id="msg_b", status="in_progress")),
        dict(type="output_text.delta", output_index=1, item_id="msg_b", delta=answer_text),
        dict(type="output_item.done", output_index=1, item=dict(answer, id="msg_b")),
        dict(type="completed", response=dict(response, status="completed",
                                             output=[dict(reason, id="rs_z", status=None), answer])),
    ]
    return [deepcopy(dict(e, type="response." + e["type"], sequence_number=i)) for i, e in enumerate(events)]


def track(events, harmony=True):
    tracker = _SSEDispatchTracker(harmony=harmony)
    for event in events:
        tracker.feed(("data: " + json.dumps(event) + "\n\n").encode())
    tracker.finish()
    return tracker.terminal_status(transport_error=None, upstream_eof=True, response_status=200)


def gate(events):
    proof = HarmonyReasoningProof()
    return validate_sse_completion(http_status=200, sse_events=[proof.observe(e) for e in events]).complete


class HarmonyV3Tests(unittest.TestCase):
    def test_later_open_action_does_not_displace_project_or_grant_authority(self):
        # Replay identical proposals under each policy, independent of model sampling.
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "rehearsal"
            coordinator = ProfileCommitCoordinator(profile, thread_id="t", working_memory_mode=V3_WORKING_MEMORY_MODE)
            coordinator.initialize_if_missing()
            aliases = AliasSnapshot.from_targets([])
            ids = []
            for turn, text, horizon in (("2", "Preserve original oral histories", "open"),
                                        ("8", "Read one local sample", "open"),
                                        ("9", "Report the result", "turn")):
                catalog = sidecar_v3.segment_raw_input(text)
                op = {"op": "head_propose", "source_seg_id": "U1", "horizon": horizon}
                proposal = validate_v3_proposal(json.dumps({"version": 3, "ops": [op]}),
                                                catalog=catalog, alias_snapshot=aliases)
                receipt = coordinator.commit_sidecar_proposal(
                    turn_id=turn, sidecar_channel=sidecar_v3.V3_SIDECAR_CHANNEL,
                    validation=proposal, catalog=catalog, alias_snapshot=aliases)
                ids.extend(receipt["created_object_ids"])
                self.assertFalse(receipt["created_request_ids"])
            project, action, _ = ids
            for mode, expected in (("open_hypotheses", (action,)), (None, (action, project))):
                view = authoritative_committed_view(profile, "t", working_memory_mode_override=mode)
                self.assertFalse(view.all_confirmed_items())
                request, result = build_and_admit_working_memory_tier0(
                    q_try={"input": []}, cf3_meta={"final_host_recovery_bytes": 0},
                    cf3_recovery_obj_ids=set(), view=view)
                self.assertEqual(result.selected_object_ids, expected)
                self.assertEqual(json.loads(result.body_json)["tag"], "unconfirmed_working_ref")
                self.assertFalse(verify_outbound_projection_h8(
                    final_request=request, view=view, effective_arm="off").passed)
                proof = verify_outbound_projection_h8(final_request=request, view=view, effective_arm="on")
                self.assertTrue(proof.passed, proof.error_message)
                self.assertEqual(proof.projected_working_ids, expected)
                self.assertFalse(proof.projected_slow_ids)

    def test_real_sidecar_through_harmony_commits_from_loopback_sse(self):
        # Exercise the shared request builder and the actual 5090D HTTP adapter together.
        op = dict(op="head_propose", source_seg_id="U1", horizon="open")
        events = stream(json.dumps(dict(version=3, ops=[op])))
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, body))
                meta = json.loads(body).get("metadata")
                echoed = [deepcopy(e) for e in events]
                for e in echoed:
                    if isinstance(e.get("response"), dict):
                        e["response"]["metadata"] = deepcopy(meta)
                payload = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in echoed)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Handler) as server:
            root = Path(tmp)
            coordinator = ProfileCommitCoordinator(
                root / "profile", thread_id="t", working_memory_mode=V3_WORKING_MEMORY_MODE,
                auth_registry=HostAuthRegistry(root / "control"))
            coordinator.initialize_if_missing()
            text = "Preserve original oral histories"
            item = dict(type="userMessage", id="u1", content=[dict(type="text", text=text)])
            msg = dict(method="item/completed", params=dict(threadId="t", turnId="a", item=item))
            native = root / "app-server-events.jsonl"
            native.write_text(json.dumps({"message": msg}) + "\n", encoding="utf-8")
            url = f"http://127.0.0.1:{server.server_port}"
            worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            try:
                receipt = sidecar_v3.run_v3_post_turn_sidecar(
                    coordinator=coordinator, turn_id="a", user_request_text=text, native_events_path=native,
                    model=MODEL, out_dir=root, enable_thinking=True, max_output_tokens=V3_OUTPUT_TOKENS,
                    transport_fn=lambda req: harmony_v3_transport(url, req, root))
            finally:
                server.shutdown()
                worker.join()

            self.assertEqual(len(requests), 1)
            path, body = requests[0]
            self.assertEqual(path, "/v1/responses")
            wire = json.loads(body)
            prompt = json.loads((root / "goal-sidecar-v3-prompt.json").read_bytes())
            audit = json.loads((root / "goal-sidecar-v3-transport.json").read_bytes())
            self.assertEqual(prompt["metadata"]["protocol_version"], "3")
            self.assertEqual(wire["metadata"], prompt["metadata"])
            self.assertTrue(all(isinstance(v, str) for v in wire["metadata"].values()))
            self.assertEqual((wire["tools"], wire["tool_choice"]), ([], "none"))
            self.assertEqual(audit["wire_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(audit["sidecar_prompt_sha256"], receipt["sidecar_prompt_sha256"])
            self.assertTrue(audit["reasoning_status_bound"])
            self.assertEqual(receipt["status"], "committed")
            self.assertEqual(receipt["protocol_version"], 3)
            self.assertEqual(len(receipt["created_object_ids"]), 1)
            self.assertFalse(receipt["created_request_ids"])
            tip = coordinator.read_committed_tip()
            self.assertEqual(tip["dispatch_registry"][receipt["dispatch_key"]]["status"], "COMMITTED")

    def test_transport_preserves_canonical_request_and_raw_events(self):
        request = dict(model=MODEL, tools=[], tool_choice="none", max_output_tokens=V3_OUTPUT_TOKENS,
                       metadata=dict(protocol_version="3", uaea_sidecar_channel=sidecar_v3.V3_SIDECAR_CHANNEL),
                       chat_template_kwargs={"enable_thinking": False})
        events = stream()
        before = deepcopy((request, events))
        raw = dict(http_status=200, sse_events=events)
        self.assertFalse(validate_sse_completion(**raw).complete)
        self.assertNotEqual(track(events, harmony=False), "completed")
        with TemporaryDirectory() as tmp, patch.object(sidecar_v3, "invoke_responses_sse_http", return_value=raw) as send:
            result = harmony_v3_transport("http://127.0.0.1:8000", request, Path(tmp))
            audit = json.loads((Path(tmp) / "goal-sidecar-v3-transport.json").read_text())
        self.assertEqual(send.call_count, 1)
        wire = send.call_args.args[1]
        self.assertEqual(wire["metadata"]["protocol_version"], "3")
        self.assertEqual(wire["reasoning"], {"effort": "medium"})
        self.assertEqual(wire["max_output_tokens"], request["max_output_tokens"])
        self.assertEqual(wire["tools"], [])
        self.assertEqual(wire["tool_choice"], "none")
        self.assertEqual(audit["wire_sha256"], hashlib.sha256(json.dumps(wire).encode()).hexdigest())
        self.assertEqual((request, events), before)
        self.assertTrue(validate_sse_completion(**result).complete)
        self.assertEqual(track(events), "completed")

    def test_sidecar_does_not_repair_bad_protocol_or_tool_permissions(self):
        request = dict(model=MODEL, tools=[], tool_choice="none", max_output_tokens=512,
                       metadata=dict(protocol_version="3", uaea_sidecar_channel=sidecar_v3.V3_SIDECAR_CHANNEL))
        with patch.object(sidecar_v3, "invoke_responses_sse_http") as send:
            for changed in (dict(tools=[{"name": "read_section"}]), dict(tool_choice="auto"),
                            dict(metadata=dict(request["metadata"], protocol_version=3)),
                            dict(metadata=dict(request["metadata"], protocol_version="03")),
                            dict(metadata=dict(request["metadata"], protocol_version="4")),
                            dict(metadata=dict(request["metadata"], turn_id=1)),
                            dict(metadata={}), dict(metadata=None), dict(model="bolt-74b")):
                with self.assertRaises(ValueError):
                    harmony_v3_transport("http://127.0.0.1:8000", dict(request, **changed), None)
            send.assert_not_called()

    def test_missing_or_contradictory_proof_does_not_complete(self):
        for change in (
            lambda e: e.pop(7), lambda e: e.append(e[-1]), lambda e: e.append(None),
            lambda e: e[0]["response"].update(model="bolt-74b"),
            lambda e: e[4].update(delta="changed"), lambda e: e[5].update(item_id="other"),
            lambda e: e[7].update(output_index=1), lambda e: e[7]["item"].update(status="incomplete"),
            lambda e: e[-1]["response"].update(id="other"),
            lambda e: e[-1]["response"]["output"][0].update(content=[]),
            lambda e: e[-1]["response"]["output"][0].update(status="failed"),
            lambda e: e[-1]["response"]["output"][1].update(status=None),
            lambda e: e[-1]["response"]["output"][1].update(response_id="other"),
        ):
            events = stream()
            change(events)
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertFalse(gate(events))
                self.assertNotEqual(track(events), "completed")

    def test_tool_call_and_disagreeing_answer_remain_invalid_sidecars(self):
        events = stream()
        events[-1]["response"]["output"][1].update(type="function_call", name="read_section")
        self.assertFalse(gate(events))
        events = stream()
        events[9]["delta"] = "other"
        self.assertFalse(gate(events))

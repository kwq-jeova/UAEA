from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.research.goal_v3.auth_commit import AuthCommitError, HostAuthRegistry, ProfileCommitCoordinator
from scripts.research.goal_v3.grounding import TurnGrounding
from scripts.research.goal_v3.projection_v3 import authoritative_committed_view
from scripts.research.goal_v3.sidecar_v3 import run_v3_post_turn_sidecar, segment_raw_input


class ProposalGroundingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.auth = HostAuthRegistry(self.root / "control")
        self.coord = ProfileCommitCoordinator(self.root / "profile", thread_id="local",
                                              auth_registry=self.auth, working_memory_mode="open_hypotheses")
        self.coord.initialize_if_missing()
        self.requests = []
        self.prior = "Preserve the original interviews"
        receipt = self.send("a", self.prior, [{"op": "head_propose", "source_seg_id": "U1", "horizon": "open"}])
        self.ids = receipt["created_object_ids"]
        self.coord.advance_turn(turn_id="turn_start:b")
        self.view = authoritative_committed_view(self.coord.profile_dir, "local",
                                                 source_registry=self.auth.source_registry, auth_registry=self.auth)
        proof = dict(thread_id="local", current_turn_id="turn_start:b", working_memory_mode="open_hypotheses",
                     projection_mode="guarded_projection", valid=True, h8_verified=True, single_snapshot_consistent=True,
                     compact=False, turn_suppression_reasons=[], committed_tip_sha256=self.view.tip_sha256,
                     outbound_dispatch_id="dispatch", h8_projected_working_ids=self.ids, working_memory_selected_ids=self.ids)
        delivery = dict(outbound_dispatch_id="dispatch", delivery_status="DELIVERED", complete_delivery=True,
                        actual_working_memory_wire_arm="on")
        scope = dict(threadId="local", turnId="b")
        args = dict(tool="read_section", arguments={"path": "PRIVATE_ARGUMENT"})
        params = dict(scope, callId="x", **args)
        result = dict(success=False, contentItems=[{"type": "inputText", "text": "PRIVATE_RESULT"}])
        item = dict(type="dynamicToolCall", id="x", status="failed", **args, **result)
        messages = [dict(method="item/tool/call", params=params),
                    dict(method="item/completed", params=dict(scope, item=item))]
        host = dict(call_id="x", host_result_recorded=True, params=params, result=deepcopy(result))
        self.context = TurnGrounding(proof, delivery, messages, [host], frozenset({"read_section"}))

    def send(self, turn, text, ops, grounding=None):
        def transport(req):
            self.requests.append(req)
            answer = json.dumps(dict(version=3, ops=ops))
            item = dict(type="message", role="assistant", status="completed",
                        content=[dict(type="output_text", text=answer)])
            response = dict(id="response", status="completed", metadata=deepcopy(req["metadata"]), output=[item])
            return dict(http_status=200, sse_events=[dict(type="response.completed", response=response)])

        path = self.root / turn / "app-server-events.jsonl"
        path.parent.mkdir(exist_ok=True)
        item = dict(type="userMessage", id="u" + turn, content=[dict(type="text", text=text)])
        msg = dict(method="item/completed", params=dict(threadId="local", turnId=turn, item=item))
        path.write_text(json.dumps({"message": msg}) + "\n")
        return run_v3_post_turn_sidecar(coordinator=self.coord, turn_id=turn, user_request_text=text,
                                        native_events_path=path, out_dir=path.parent,
                                        transport_fn=transport, grounding=grounding)

    def test_matched_receipts_and_prior_reference_are_not_sources(self):
        bad = [{"op": "head_propose", "source_seg_id": "U2", "horizon": "open"}]
        receipt = self.send("b", "Check this sample", bad, self.context)
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["created_object_ids"], [])
        req = self.requests[-1]
        self.assertEqual(req["metadata"]["grounding_version"], "1")
        self.assertEqual(req["tools"], [])
        self.assertEqual(req["tool_choice"], "none")
        body = req["input"][1]["content"][0]["text"]
        advisory, catalog = body.split("</uaea.v3_grounding>")
        self.assertIn(self.prior, advisory)
        self.assertNotIn(self.prior, catalog)
        self.assertIn('"aliases":[]', catalog)
        self.assertIn('"success":false', advisory)
        self.assertNotIn("PRIVATE_", body)
        self.assertEqual(receipt["sidecar_prompt_sha256"],
                         hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
        stored = self.root / "b/goal-sidecar-v3-prompt.json"
        before = stored.read_bytes()
        self.assertTrue(self.send("b", "Check this sample", bad, self.context)["idempotent_replay"])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(stored.read_bytes(), before)

    def test_off_shadow_stale_and_unverified_references_are_not_projected(self):
        for changes in ({"projection_mode": "shadow_capture"}, {"compact": True}, {"valid": False},
                        {"working_memory_mode": "off"}, {"committed_tip_sha256": "stale"},
                        {"turn_suppression_reasons": ["suppress"]}, {"thread_id": "other"},
                        {"h8_verified": False}, {"outbound_dispatch_id": "different"},
                        {"working_memory_selected_ids": ["invented"], "h8_projected_working_ids": ["invented"]}):
            with self.subTest(changes=changes):
                ctx = replace(self.context, proof=dict(self.context.proof, **changes))
                self.assertIsNone(ctx.render(self.view, "b", "turn_start:b"))
        self.assertIsNone(self.context.render(self.view, "b", "turn_start:c"))
        with self.assertRaises(AuthCommitError):
            self.coord.begin_sidecar_dispatch(turn_id="b", sidecar_channel="test", catalog=segment_raw_input("b"),
                                              alias_snapshot=self.view.build_alias_snapshot(), expected_tip_sha256="stale")

    def test_fresh_dispatch_and_disabled_mode(self):
        for mode in ("off", "open_hypotheses"):
            coord = ProfileCommitCoordinator(self.root / mode, thread_id="local", working_memory_mode=mode)
            coord.initialize_if_missing()
            view = authoritative_committed_view(coord.profile_dir, "local")
            ctx = replace(self.context, messages=[], host_results=[],
                          proof=dict(self.context.proof, committed_tip_sha256=view.tip_sha256,
                                     working_memory_mode=mode, h8_projected_working_ids=[], working_memory_selected_ids=[]),
                          delivery=dict(self.context.delivery, actual_working_memory_wire_arm="off"))
            result = ctx.render(view, "b", "turn_start:b")
            if mode == "off":
                self.assertIsNone(result)
            else:
                self.assertEqual(json.loads(result)["unconfirmed_references"], [])
            self.assertIsNone(ctx.render(view, "b", "turn_start:other"))

    def test_unconfirmed_reference_never_becomes_target_alias(self):
        receipt = self.send("b", "A new objective", [
            {"op": "head_propose", "source_seg_id": "U1", "parent_head_alias": "H1", "horizon": "open"}
        ], self.context)
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["error_code"], "UNKNOWN_TARGET_ALIAS")
        self.assertFalse(receipt["created_request_ids"])
        self.assertFalse(self.coord.read_committed_tip()["local_auth_ledger"])

    def test_same_scope_joint_proof_only_and_no_double_count(self):
        def receipts(ctx):
            return json.loads(ctx.render(self.view, "b", "turn_start:b"))["current_dynamic_tool_receipts"]
        ctx = self.context
        duplicated = replace(ctx, messages=ctx.messages * 2, host_results=ctx.host_results * 2)
        self.assertEqual(receipts(duplicated)["matched_count"], 1)
        self.assertEqual(receipts(replace(ctx, host_results=[]))["matched_count"], 0)
        fake = dict(method="item/completed", params=dict(threadId="local", turnId="b",
                    item=dict(type="agentMessage", text="I read the sample successfully")))
        self.assertEqual(receipts(replace(ctx, messages=[fake], host_results=[]))["recent"], [])
        changed = deepcopy(ctx.host_results)
        changed[0]["result"]["success"] = True
        self.assertEqual(receipts(replace(ctx, host_results=changed)), {"verified": False})
        self.assertEqual(ctx._receipts("local", "other")["matched_count"], 0)
        self.assertEqual(ctx._receipts("other", "b")["matched_count"], 0)

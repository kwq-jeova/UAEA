from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from harness.codex_dynamic_tools import HarnessToolDispatch  # noqa: E402
from research.goal_continuity import ContinuityJournal, PersistentGoals  # noqa: E402
from runtime.action_request import ActionRequest  # noqa: E402
from runtime.capability import ToolResult  # noqa: E402
from runtime.semantic_observation import ExecutionObservation  # noqa: E402


class _FakeStep:
    def __init__(self, data):
        self._data = data
        self.execution_observation_id = data["execution_observation_id"]
        self.workflow_id = data["workflow_id"]
        self.action = data["action"]

    def to_dict(self):
        return deepcopy(self._data)


class _FakeState:
    def __init__(self, thread_id, step_runs):
        self.thread_id = thread_id
        self.current_task_id = "task-1"
        self.runtime_objects = type("RO", (), {"step_runs": step_runs, "objects": []})()


class _FakeSemantic:
    def __init__(self, state):
        self._st = state

    def _state_for(self, _tid):
        return self._st


class GoalContinuityDeltaTests(unittest.TestCase):
    def test_input_witnesses_can_grow_without_replacing_original(self):
        saved = {"object_id": "i1", "metadata": {"text": "original"},
                 "source_event_ids": ["user-message", "turn-start"]}
        store = SimpleNamespace(inputs={"i1": deepcopy(saved)}, handled={})
        goals = PersistentGoals(None, Path("unused"), store)

        def delta(**changes):
            current = dict(saved, **changes)
            return goals._new_inputs([SimpleNamespace(object_id="i1", to_dict=lambda: current)])

        self.assertEqual(delta(source_event_ids=[*saved["source_event_ids"], "turn-end"]), [])
        for ids in (["user-message"], ["replacement", "turn-start"],
                    ["turn-start", "user-message"], [*saved["source_event_ids"], "turn-start"]):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, "Input identity reused"):
                delta(source_event_ids=ids)
        with self.assertRaisesRegex(ValueError, "Input identity reused"):
            delta(metadata={"text": "changed"}, source_event_ids=[*saved["source_event_ids"], "later"])
        self.assertEqual(store.inputs["i1"], saved)

    def _seed_turn_artifacts(self, workdir: Path, thread_id: str, specs):
        native_rows = []
        traj_rows = []
        steps = []
        for cid, oid, turn_id, wf_id, body in specs:
            args = {"url": f"https://example.test/{cid}"}
            content_hash = hashlib.sha256(body.encode()).hexdigest()
            full_data = {
                "url": args["url"],
                "content": body,
                "content_excerpt": body,
                "content_length": len(body),
                "content_hash": content_hash,
            }
            obs_obj = ExecutionObservation(
                oid, "web.fetch", "web_fetch", "success", "fetched", deepcopy(full_data)
            )
            obs_meta = obs_obj.to_event_metadata()
            decision = {
                "schema": "uaea.execution_contract.v1",
                "action_id": cid,
                "allowed": True,
                "workflow_id": wf_id,
                "input_id": f"input:{cid}",
                "proposed_parameters": deepcopy(args),
            }
            dispatch = HarnessToolDispatch(
                thread_id,
                turn_id,
                cid,
                "web_fetch",
                ActionRequest("web.fetch", deepcopy(args), request_id=cid),
                ToolResult(True, "fetched", deepcopy(full_data)),
                ExecutionObservation(**deepcopy(obs_meta)),
                max_output_chars=12000,
                execution_decision=deepcopy(decision),
            )
            app_resp = dispatch.to_app_server_response()
            native_rows.append({"message": {"method": "item/tool/call", "params": {
                "threadId": thread_id, "turnId": turn_id, "callId": cid,
                "tool": "web_fetch", "arguments": deepcopy(args),
            }}})
            native_rows.append({"message": {"method": "item/completed", "params": {
                "threadId": thread_id, "turnId": turn_id,
                "item": {
                    "type": "dynamicToolCall",
                    "id": cid,
                    "status": "completed",
                    "contentItems": app_resp["contentItems"],
                },
            }}})
            identity = {"thread_id": thread_id, "turn_id": turn_id, "item_id": cid}
            traj_rows.append({"event_type": "EXECUTION_DECISION", "identity": identity, "payload": deepcopy(decision)})
            traj_rows.append({"event_type": "OBSERVATION", "identity": identity, "payload": {
                "execution_observation": deepcopy(obs_meta),
                "decision": deepcopy(decision),
            }})
            steps.append(_FakeStep({
                "execution_observation_id": oid,
                "workflow_id": wf_id,
                "action": {
                    "harness": {"call_id": cid, "turn_id": turn_id, "input_id": f"input:{cid}"},
                    "execution_contract": deepcopy(decision),
                    "arguments": deepcopy(args),
                    "host_execution_receipt": {
                        "execution_observation": deepcopy(obs_meta),
                        "result": {"ok": True, "message": "fetched", "data": deepcopy(full_data)},
                    },
                },
            }))
        (workdir / "app-server-events.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in native_rows) + "\n", encoding="utf-8")
        (workdir / "execution-contract.trajectory.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in traj_rows) + "\n", encoding="utf-8")
        return steps

    def test_delta_observations_stay_O1_and_reload_identically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            run_dir = root / "run"
            run_dir.mkdir()
            specs = [
                (f"call-{i}", f"obs-{i}", f"turn-{i}", "wf-1", f"payload-body-{i}-" + ("x" * 2000))
                for i in range(1, 5)
            ]
            steps = self._seed_turn_artifacts(run_dir, "thread-1", specs)
            state = _FakeState("thread-1", steps)
            sem = _FakeSemantic(state)

            with ContinuityJournal(profile, create=True) as store:
                goals = PersistentGoals(sem, run_dir / "goal-events.jsonl", store)
                goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 1})
                size_after_1 = store.path.stat().st_size
                self.assertEqual(set(store.observations), {"obs-1", "obs-2", "obs-3", "obs-4"})

                # Subsequent 5 non-tool turns must stay O(1) and emit empty delta maps.
                for turn in range(2, 7):
                    goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": turn})
                size_after_6 = store.path.stat().st_size
                delta_per_turn = (size_after_6 - size_after_1) / 5.0
                self.assertLess(delta_per_turn, 1024, f"Expected O(1) <1KB/turn, got {delta_per_turn}")

                rows = [json.loads(l) for l in store.path.read_text(encoding="utf-8").splitlines()]
                for row in rows[2:]:
                    self.assertEqual(row["payload"]["observations"], {})
                    self.assertEqual(row["payload"]["observation_bindings"], {})
                    self.assertEqual(row["payload"]["origins"], {})

                # Turn 7 adds obs-5 -> only obs-5 appears in the delta row.
                specs.append(("call-5", "obs-5", "turn-7", "wf-1", "payload-body-5-" + ("y" * 2000)))
                state.runtime_objects.step_runs = self._seed_turn_artifacts(run_dir, "thread-1", specs)
                goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 7})
                row7 = json.loads(store.path.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(set(row7["payload"]["observations"]), {"obs-5"})
                self.assertEqual(set(row7["payload"]["observation_bindings"]), {"obs-5"})
                self.assertEqual(set(row7["payload"]["origins"]), {"obs-5"})
                expected_obs = deepcopy(store.observations)
                expected_bindings = deepcopy(store.observation_bindings)
                expected_origins = deepcopy(store.origins)

            # Fresh reload from disk reconstructs identical cumulative state.
            with ContinuityJournal(profile, create=False) as reloaded:
                self.assertEqual(reloaded.observations, expected_obs)
                self.assertEqual(reloaded.observation_bindings, expected_bindings)
                self.assertEqual(reloaded.origins, expected_origins)

    def test_conflicting_reused_observation_fails_closed_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            run_dir = root / "run"
            run_dir.mkdir()
            steps = self._seed_turn_artifacts(run_dir, "thread-1", [
                ("call-1", "obs-1", "turn-1", "wf-1", "original-body"),
            ])
            state = _FakeState("thread-1", steps)
            sem = _FakeSemantic(state)

            with ContinuityJournal(profile, create=True) as store:
                goals = PersistentGoals(sem, run_dir / "goal-events.jsonl", store)
                goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 1})
                bytes_before = store.path.read_bytes()

                # Reuse obs-1 with different content -> must fail closed and write 0 bytes.
                state.runtime_objects.step_runs = self._seed_turn_artifacts(run_dir, "thread-1", [
                    ("call-1", "obs-1", "turn-1", "wf-1", "tampered-body"),
                ])
                with self.assertRaisesRegex(ValueError, "Observation identity reused"):
                    goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 2})
                self.assertEqual(store.path.read_bytes(), bytes_before)

    def test_conflicting_reused_binding_fails_closed_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            run_dir = root / "run"
            run_dir.mkdir()
            steps = self._seed_turn_artifacts(run_dir, "thread-1", [
                ("call-1", "obs-1", "turn-1", "wf-1", "original-body"),
            ])
            state = _FakeState("thread-1", steps)
            sem = _FakeSemantic(state)

            with ContinuityJournal(profile, create=True) as store:
                goals = PersistentGoals(sem, run_dir / "goal-events.jsonl", store)
                goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 1})
                bytes_before = store.path.read_bytes()

                # Reuse obs-1 with tampered workflow binding -> must fail closed and write 0 bytes.
                state.runtime_objects.step_runs = self._seed_turn_artifacts(run_dir, "thread-1", [
                    ("call-1", "obs-1", "turn-1", "wf-tampered", "original-body"),
                ])
                with self.assertRaisesRegex(ValueError, "Observation binding conflict"):
                    goals._event("thread-1", "RESEARCH_GOAL_TURN", {"turn": 2})
                self.assertEqual(store.path.read_bytes(), bytes_before)


if __name__ == "__main__":
    unittest.main()

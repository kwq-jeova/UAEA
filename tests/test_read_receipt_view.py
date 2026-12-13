import copy
import unittest

from harness.read_receipt_view import CAPABILITY, read_receipt_view


def step(tid, cid, path, status):
    return {"action": {"harness": {"call_id": cid, "turn_id": tid},
                       "execution_contract": {"capability": CAPABILITY, "action_id": cid,
                                              "workflow_id": "w", "allowed": True,
                                              "effective_parameters": {"path": path, "section_index": 1}},
                       "host_execution_receipt": {"execution_observation": {
                           "observation_id": "obs:" + cid, "capability": CAPABILITY,
                           "status": status, "message": "outside allowed files"}}}}


class ReadReceiptViewTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {"thread_id": "s", "task_id": "w", "last_turn_id": "t8",
                         "current_input_id": "u8", "last_user_input": "Read missing.md",
                         "workflow_continuity": {"workflow_id": "w", "turn_receipts": [{"turn_id": "t8"}],
                                                 "attempts": [step("t6", "a", "d/ledger.md", "success")]}}

    def view(self, answer, **overrides):
        args = dict(thread_id="s", turn_id="t8", input_id="u8", item_id="msg")
        return read_receipt_view(self.snapshot, answer=answer, **(args | overrides))

    def test_claim_without_step_and_distinct_historical_path(self):
        saved = copy.deepcopy(self.snapshot)
        view = self.view("Read failed: missing.md; prior `d/ledger.md`. ledger.md was read.")
        files = {r["path"]: r for r in view["files"]}
        self.assertIsNone(files["missing.md"]["current"])
        self.assertIsNone(files["missing.md"]["prior"])
        self.assertEqual(files["d/ledger.md"]["prior"]["call_id"], "a")
        self.assertIsNone(files["ledger.md"]["prior"])
        self.assertEqual(saved, self.snapshot)

    def test_current_rejection_retains_reason_and_prior_success(self):
        self.snapshot["workflow_continuity"]["attempts"].append(step("t8", "b", "d/ledger.md", "failure"))
        entry = self.view("no named object")["files"][0]
        self.assertEqual(entry["path"], "d/ledger.md")
        self.assertEqual(entry["prior"]["status"], "success")
        self.assertEqual(entry["current"]["observation_id"], "obs:b")
        self.assertEqual(entry["current"]["detail"], "outside allowed files")

    def test_unbound_calls_and_missing_receipts_do_not_attest(self):
        for change in ("no_receipt", "different_call", "other_workflow"):
            with self.subTest(change=change):
                action = step("t8", "b", "missing.md", "success")["action"]
                if change == "no_receipt":
                    action.pop("host_execution_receipt")
                elif change == "different_call":
                    action["execution_contract"]["action_id"] = "other"
                else:
                    action["execution_contract"]["workflow_id"] = "foreign"
                self.snapshot["workflow_continuity"]["attempts"] = [{"action": action}]
                self.assertIsNone(self.view("success")["files"][0]["current"])
        for key in ("thread_id", "turn_id", "input_id"):
            self.assertIsNone(self.view("hello", **{key: "wrong"}))
        self.snapshot["workflow_continuity"]["turn_receipts"] = []
        self.assertIsNone(self.view("hello"))

    def test_bounded_receipts_prioritize_real_actions(self):
        self.snapshot["workflow_continuity"]["attempts"].append(step("t8", "b", "file with spaces.md", "success"))
        view = self.view(" ".join(f"x{i}.md" for i in range(12)))
        self.assertEqual(view["files"][0]["path"], "file with spaces.md")
        self.assertEqual(len(view["files"]), 8)
        self.assertEqual(view["omitted_files"], 6)

    def test_unrelated_turn_is_quiet(self):
        self.snapshot["last_user_input"] = "continue"
        self.assertIsNone(self.view("hi"))

    def test_sentence_punctuation_is_not_a_file_extension(self):
        self.snapshot["last_user_input"] = ""
        rows = self.view("Only report.md. Not report.md.bak")["files"]
        self.assertEqual([entry["path"] for entry in rows], ["report.md"])

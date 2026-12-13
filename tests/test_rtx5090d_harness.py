import contextlib
import io
import socket
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.io_contract import runtime_facts_context
from harness.responses_bridge import _without_native_questions
from harness.version_manifest import identify_harness

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import h3_harness_interactive_repl as repl
from rtx5090d_repl import check_service_port, harmony_sidecar_payload


class RtxLauncherTests(unittest.TestCase):
    def test_sidecar_keeps_budget_and_no_tools(self):
        req = {"model": "gpt-oss-20b", "tools": [], "input": [{"role": "user"}],
               "max_output_tokens": 512, "chat_template_kwargs": {"enable_thinking": False}}
        out = harmony_sidecar_payload(req)
        self.assertEqual(out["reasoning"], {"effort": "low"})
        self.assertNotIn("chat_template_kwargs", out)
        self.assertIn("chat_template_kwargs", req)
        for field in ("model", "tools", "input", "max_output_tokens"):
            self.assertEqual(out[field], req[field])

    def test_port_check_does_not_attach_to_listener(self):
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("127.0.0.1", 0))
            other.listen(1)
            port = other.getsockname()[1]
            with self.assertRaises(OSError):
                check_service_port(port)
        check_service_port(port)

    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_research_requires_pinned_177_and_managed_profile(self, _host):
        base = ["--profile", "5090d", "--rtx-harness"]
        old = repl.parse_args(base + ["0.170.0"])
        new = repl.parse_args(base + ["0.177.0", "--rtx-daily", "research"])
        self.assertEqual(identify_harness(old.codex_bin)["tag"], "rust-v0.170.0")
        self.assertEqual(identify_harness(new.codex_bin)["tag"], "rust-v0.177.0")
        self.assertNotEqual(old.codex_home_root, new.codex_home_root)
        self.assertEqual((new.model, new.vllm_mode, new.context), ("gpt-oss-20b", "managed", 32768))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            repl.parse_args(base + ["0.170.0", "--rtx-daily", "research"])

    def test_harmony_projection_does_not_flatten_or_grant_tools(self):
        native = {"type": "namespace", "name": "message_user",
                  "tools": [{"type": "function", "name": "request_user_input"}]}
        other = [dict(native, name="different"), {"type": "function", "name": "read_section"},
                 dict(native, tools=native["tools"] + [{"name": "unrecognized"}])]
        raw = {"tools": [native, *other], "input": [{"role": "user", "content": "hello"}]}
        projected, decisions = _without_native_questions(raw)
        self.assertEqual(projected, dict(raw, tools=other))
        self.assertFalse(decisions[0]["creates_execution_or_authorization"])
        self.assertEqual(raw["tools"][0], native)
        self.assertEqual(_without_native_questions(projected), (projected, ()))

    def test_questions_fact_matches_profile(self):
        with tempfile.TemporaryDirectory() as root:
            for enabled in (True, False):
                repl.write_config(Path(root), "http://127.0.0.1:8000", 32768,
                                  research_isolation=True, native_questions=enabled)
                conf = tomllib.loads((Path(root) / "config.toml").read_text())
                fact = runtime_facts_context(harness_config=conf)["uaea.runtime_facts.interaction"]["value"]
                self.assertEqual("supports native request_user_input" in fact, enabled)
                self.assertEqual("never grants permission" in fact, not enabled)

import contextlib
import io
import os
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
from rtx5090d_repl import (
    DAILY_HOME, check_service_port, configure_daily, daily_arguments, harmony_sidecar_payload, managed_slot,
)


class RtxLauncherTests(unittest.TestCase):
    menu = ["--profile", "5090d", "--rtx-harness", "0.177.0", "--rtx-daily", "menu",
            "--rtx-session", "archive_1", "--expected-profile", "selected-identity"]

    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_v3_is_opt_in_only_in_isolated_rehearsals(self, _host):
        for mode in ("research", "shadow", "rehearsal", "rehearsal-v3"):
            args = repl.parse_args(self.menu[:5] + [mode])
            path, projection, argv = daily_arguments(args, Path("run"))
            if mode != "rehearsal-v3":
                self.assertNotIn("--goal-protocol", argv)
                self.assertNotIn("--v3-control-root", argv)
                continue
            self.assertEqual(path, DAILY_HOME / "rehearsal-profiles/run")
            self.assertEqual(projection, "guarded_projection")
            self.assertIn("--goal-sidecar", argv)
            self.assertIn("--rehearsal", argv)
            self.assertEqual(argv[-6:], ["--goal-protocol", "3", "--working-memory-mode", "soft_reference",
                                         "--v3-control-root", str(DAILY_HOME / "rehearsal-control/run")])

    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_menu_uses_one_daily_profile_and_preserves_picker_identity(self, _host):
        for mode in ("baseline", "shadow_capture", "guarded_projection"):
            with self.subTest(mode=mode):
                args = repl.parse_args(self.menu + ["--rtx-goal-mode", mode])
                path, projection, argv = daily_arguments(args, Path("run"))
                self.assertEqual(path, DAILY_HOME / "real-user/archive_1")
                self.assertEqual(projection, mode)
                expected = ["--profile", "archive_1", "--expected-profile", "selected-identity"]
                if mode != "baseline":
                    expected += ["--goal-sidecar", "--goal-projection-mode", mode]
                self.assertEqual(argv, expected)

    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_menu_rejects_missing_identity_invalid_profile_and_other_entrypoints(self, _host):
        for args in (self.menu[:-2], self.menu[:7] + ["../other"] + self.menu[8:],
                     self.menu[:3] + ["0.170.0"] + self.menu[4:],
                     self.menu[:5] + ["research"] + self.menu[6:], []):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                repl.parse_args(args + ["--rtx-goal-mode", "baseline"])

    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_menu_branches_only_from_5090d_user_checkpoints(self, _host):
        with tempfile.TemporaryDirectory() as tmp, patch("rtx5090d_repl.DAILY_HOME", Path(tmp) / "rtx"):
            for root in ("rtx/real-user", "rtx/rehearsal-profiles", "other/real-user"):
                source = Path(tmp) / root / "source/runs/turn-1"
                source.mkdir(parents=True)
                args = repl.parse_args(self.menu + ["--rtx-goal-mode", "baseline", "--branch-from", str(source)])
                if root == "rtx/real-user":
                    self.assertEqual(daily_arguments(args, Path("run"))[2][-2:], ["--branch-from", str(source.resolve())])
                else:
                    with self.assertRaises(ValueError):
                        daily_arguments(args, Path("run"))

    def test_daily_catalog_ignores_inherited_n1x_settings(self):
        keys = ("UAEA_DAILY_CONFIG", "UAEA_HARNESS_BIN", "UAEA_LAUNCH_BUNDLE",
                "UAEA_B1_MAMBA_SSM_DTYPE", "UAEA_B1_RETENTION_INTERVAL")
        with patch.dict(os.environ, dict.fromkeys(keys, "other")), patch.object(sys, "path", sys.path.copy()):
            configure_daily()
            self.assertEqual(os.environ["UAEA_RUNTIME_BASE"], str(DAILY_HOME))
            self.assertEqual(os.environ["UAEA_DAILY_ADAPTER"], "gpt-oss-20b")
            self.assertTrue(set(keys).isdisjoint(os.environ))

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

    @unittest.skipUnless(sys.platform == "linux", "WSL managed service")
    @patch("harness.version_manifest.current_platform", return_value="linux-x86_64")
    def test_managed_startup_reserves_gpu_before_port_is_bound(self, _host):
        with tempfile.TemporaryDirectory() as tmp, patch("rtx5090d_repl.SERVICE_LOCK", Path(tmp) / "gpu.lock"):
            with managed_slot() as first, patch.object(repl, "_run_session") as launch:
                self.assertTrue(first)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(repl.run(repl.parse_args(["--profile", "5090d"])), 2)
                launch.assert_not_called()
            with managed_slot() as next_session:
                self.assertTrue(next_session)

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

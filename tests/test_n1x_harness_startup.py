from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import tomllib
from unittest import TestCase
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import h3_harness_interactive_repl as repl
import h3_context_characterization as context
from harness.version_manifest import identify_harness, load_manifest, selected_harness, verify_binary_digest


class N1XHarnessStartupTests(TestCase):
    def test_platform_selection_preserves_x86_records_and_identifies_arm_binary(self):
        manifest = load_manifest()
        original = manifest["versions"]["rust-v0.163.0"]
        with patch("harness.version_manifest.current_platform", return_value="linux-x86_64"):
            x86 = selected_harness("rust-v0.163.0")
        with patch("harness.version_manifest.current_platform", return_value="linux-aarch64"):
            arm = selected_harness("rust-v0.163.0")
        self.assertEqual(x86["binary"], original["binary"])
        self.assertEqual(x86["binary_sha256"], original["binary_sha256"])
        self.assertEqual(arm["commit"], x86["commit"])
        self.assertEqual(arm["build_target"], "aarch64-unknown-linux-gnu")
        self.assertEqual(identify_harness(Path(arm["binary"]))["commit"], arm["commit"])

    def test_bundled_bwrap_digest_mismatch_is_rejected(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "codex"
            binary.write_bytes(b"codex")
            (binary.parent / "codex-resources").mkdir()
            (binary.parent / "codex-resources" / "bwrap").write_bytes(b"unexpected")
            with self.assertRaisesRegex(RuntimeError, "bwrap checksum"):
                verify_binary_digest(binary, {
                    "binary_sha256": hashlib.sha256(b"codex").hexdigest(),
                    "bwrap_sha256": hashlib.sha256(b"expected").hexdigest(),
                })

    @patch("harness.version_manifest.current_platform", new=lambda: "linux-aarch64")
    def test_n1x_profile_and_legacy_h3_defaults(self):
        n1x = repl.parse_args(["--profile", "n1x"])
        self.assertEqual((n1x.context, n1x.base_url, n1x.vllm_mode),
                         (32768, "http://127.0.0.1:8000", "external"))
        self.assertEqual(n1x.model, "Qwen2.5-14B-Instruct-AWQ")
        self.assertNotIn("/mnt/", str(n1x.result_root))
        with patch("harness.version_manifest.current_platform", return_value="linux-x86_64"):
            h3 = repl.parse_args(["--profile", "h3"])
            self.assertEqual(h3.codex_bin, Path(load_manifest()["versions"]["rust-v0.163.0"]["binary"]))
        self.assertEqual((h3.context, h3.base_url, h3.vllm_mode),
                         (32768, "http://127.0.0.1:8002", "managed"))
        self.assertEqual(h3.model, context.DEFAULT_MODEL)

    @patch("harness.version_manifest.current_platform", new=lambda: "linux-aarch64")
    def test_n1x_rejects_managed_or_frozen_endpoint(self):
        for flags, reason in ((["--vllm-mode", "managed"], "Managed H3 keeps"),
                              (["--context", "8192"], "invalid choice"),
                              (["--base-url", "http://127.0.0.1:8001"], "excluding frozen 8001"),
                              (["--generation-diagnostics"], "require a managed service")):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    repl.parse_args(["--profile", "n1x", *flags])
                self.assertIn(reason, err.getvalue())

    def test_external_health_rejects_wrong_model_and_oversized_context(self):
        for data in ({"data": [{"id": "wrong"}]},
                     {"data": [{"id": "actual", "max_model_len": 8192}]}):
            with self.subTest(data=data):
                response = io.StringIO(json.dumps(data))
                with patch.object(context.urllib.request, "urlopen", return_value=response):
                    with self.assertRaises(RuntimeError):
                        context.wait_for_external_health("http://127.0.0.1:8000", "actual", 32768, 2)

    @patch("harness.version_manifest.current_platform", new=lambda: "linux-aarch64")
    def test_external_exit_and_failure_never_start_or_stop_service(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = repl.parse_args(["--profile", "n1x", "--result-root", str(root / "results"),
                                       "--codex-home-root", str(root / "home"),
                                       "--workspace-root", str(root / "workspace")])
                app = Mock()
                if fail:
                    app.start.side_effect = RuntimeError("initialize failed")
                with patch.object(repl, "load_web_environment"), \
                     patch.object(repl, "wait_for_external_health", return_value=0.1), \
                     patch.object(repl, "start_vllm") as start, \
                     patch.object(repl, "stop_process") as stop, \
                     patch.object(repl, "build_interactive_adapter", return_value=Mock()), \
                     patch.object(repl, "InteractiveAppServer", return_value=app), \
                     patch.object(repl, "read_user_input", return_value="exit"), \
                     contextlib.redirect_stdout(io.StringIO()):
                    if fail:
                        with self.assertRaises(RuntimeError):
                            repl.run(args)
                    else:
                        self.assertEqual(repl.run(args), 0)
                    start.assert_not_called()
                    stop.assert_not_called()
                    app.close.assert_called_once()
                config = next((root / "home").glob("*/config.toml"))
                config = tomllib.loads(config.read_text())
                self.assertEqual(config["model"], args.model)
                self.assertEqual(config["model_context_window"], 32768)

    def test_n1x_disables_out_of_scope_native_tools_without_changing_h3_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            context.write_config(home, "http://127.0.0.1:8000", 32768,
                                 model="Qwen2.5-14B-Instruct-AWQ", n1x=True)
            n1x = tomllib.loads((home / "config.toml").read_text())
            self.assertEqual(n1x["web_search"], "disabled")
            for key in ("multi_agent", "multi_agent_v2", "goals", "memories", "view_image"):
                self.assertFalse(n1x["features"][key])
            context.write_config(home, "http://127.0.0.1:8002", 32768)
            h3 = tomllib.loads((home / "config.toml").read_text())
            self.assertNotIn("web_search", h3)
            self.assertNotIn("multi_agent", h3["features"])
            self.assertNotIn("goals", h3["features"])

    def test_wrong_platform_profiles_are_rejected(self):
        for host, profile in [("linux-x86_64", "n1x"), ("linux-aarch64", "h3")]:
            with self.subTest(host=host), patch("harness.version_manifest.current_platform", return_value=host), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    repl.parse_args(["--profile", profile])

    def test_missing_arm_version_never_falls_back_to_x86(self):
        with patch("harness.version_manifest.current_platform", return_value="linux-aarch64"):
            with self.assertRaisesRegex(ValueError, "no fallback"):
                selected_harness("rust-v0.154.0")

    def test_elf_architecture_guard_includes_explicit_binary_overrides(self):
        from harness.version_manifest import verify_binary_platform
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "codex"
            for machine, host in [(183, "linux-aarch64"), (62, "linux-x86_64")]:
                header = bytearray(20)
                header[:6] = bytes((127, 69, 76, 70, 2, 1))
                header[18:20] = machine.to_bytes(2, "little")
                binary.write_bytes(header)
                with patch("harness.version_manifest.current_platform", return_value=host):
                    record = {"tag": "explicit_binary_override"}
                    verify_binary_platform(binary, record)
                    self.assertTrue(record["binary_platform_verified"])
                other = "linux-x86_64" if host == "linux-aarch64" else "linux-aarch64"
                with patch("harness.version_manifest.current_platform", return_value=other):
                    with self.assertRaisesRegex(RuntimeError, "native 64-bit ELF"):
                        verify_binary_platform(binary, {"tag": "explicit_binary_override"})

    def test_registered_binary_override_cannot_cross_platforms(self):
        manifest = load_manifest()["versions"]["rust-v0.163.0"]
        for host, profile, binary in [
            ("linux-x86_64", "h3", manifest["platforms"]["linux-aarch64"]["binary"]),
            ("linux-aarch64", "n1x", manifest["binary"]),
        ]:
            with self.subTest(host=host), patch("harness.version_manifest.current_platform", return_value=host), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    repl.parse_args(["--profile", profile, "--codex-bin", binary])

    def test_strict_codex_version_parser_rejects_prerelease_4part_and_trailing_text(self):
        from h3_context_characterization import parse_codex_version
        self.assertEqual(parse_codex_version("codex-cli 0.169.9"), (0, 169, 9))
        self.assertLess(parse_codex_version("codex-cli 0.169.9"), (0, 170, 0))
        self.assertEqual(parse_codex_version("codex-cli 0.170.0"), (0, 170, 0))
        self.assertEqual(parse_codex_version("codex-cli 0.177.0"), (0, 177, 0))
        for bad in (
            "codex-cli 0.170.0-rc.1",
            "codex-cli 0.177.0.1",
            "codex-cli 0.177.0 extra",
            "codex-cli 0.177.0 trailing text",
            "invalid-version",
            "",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_codex_version(bad))

    def test_config_toml_overrides_preserve_comments_quoted_keys_multiline_strings_and_0600_mode(self):
        import os
        import stat
        from h3_context_characterization import apply_runtime_config_overrides
        multiline_notes = (
            "Header line\n"
            "[model_providers.uaea_local_vllm]\n"
            'base_url = "http://127.0.0.1:9999/v1"\n'
            "[features]\n"
            "untrusted_as_tool_output = true\n"
        )
        raw_toml = (
            'model_instructions_file = "/tmp/persona.txt"\n'
            f'notes = """\n{multiline_notes}"""\n'
            "\n"
            "[features] # active\n"
            "skill_search = false\n"
            "\n"
            "[model_providers.uaea_local_vllm] # local bridge\n"
            'name = "UAEA local vLLM"\n'
            '"base_url" = "http://127.0.0.1:8003/v1"\n'
            'wire_api = "responses"\n'
            'http_headers = { "X-UAEA-Session" = "secret-token-123" }\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(raw_toml, encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            old_umask = os.umask(0o022)
            try:
                # Case A: target base_url ALREADY matches (must still preserve notes verbatim & 0600!)
                apply_runtime_config_overrides(
                    cfg_path, base_url="http://127.0.0.1:8003", untrusted_as_tool_output=False
                )
                parsed_a = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(parsed_a["notes"], multiline_notes)
                self.assertEqual(parsed_a["model_instructions_file"], "/tmp/persona.txt")
                self.assertIs(parsed_a["features"]["untrusted_as_tool_output"], False)
                self.assertIs(parsed_a["features"]["skill_search"], False)
                self.assertEqual(parsed_a["model_providers"]["uaea_local_vllm"]["base_url"], "http://127.0.0.1:8003/v1")
                self.assertEqual(
                    parsed_a["model_providers"]["uaea_local_vllm"]["http_headers"]["X-UAEA-Session"],
                    "secret-token-123",
                )
                self.assertEqual(stat.S_IMODE(os.stat(cfg_path).st_mode), 0o600)

                # Case B: rewrite base_url to dynamic bridge port while preserving notes & 0600 under umask 022
                apply_runtime_config_overrides(
                    cfg_path, base_url="http://127.0.0.1:41234", untrusted_as_tool_output=False
                )
                parsed_b = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(parsed_b["notes"], multiline_notes)
                self.assertEqual(parsed_b["model_providers"]["uaea_local_vllm"]["base_url"], "http://127.0.0.1:41234/v1")
                self.assertEqual(stat.S_IMODE(os.stat(cfg_path).st_mode), 0o600)
            finally:
                os.umask(old_umask)

    def test_config_toml_array_of_tables_both_key_orders_and_nested_subtables(self):
        from h3_context_characterization import apply_runtime_config_overrides
        cases = [
            (
                "subtable_before_scalar",
                (
                    'model_provider = "uaea_local_vllm"\n\n'
                    "[[example]]\n"
                    "settings = { enabled = true, nested = { depth = 2 } }\n"
                    'title = "keep"\n\n'
                    "[features]\n"
                    "skill_search = false\n\n"
                    "[model_providers.uaea_local_vllm]\n"
                    'base_url = "http://127.0.0.1:8003/v1"\n'
                ),
            ),
            (
                "scalar_before_subtable",
                (
                    'model_provider = "uaea_local_vllm"\n\n'
                    "[[example]]\n"
                    'title = "keep"\n'
                    "settings = { enabled = true, nested = { depth = 2 } }\n\n"
                    "[features]\n"
                    "skill_search = false\n\n"
                    "[model_providers.uaea_local_vllm]\n"
                    'base_url = "http://127.0.0.1:8003/v1"\n'
                ),
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for label, raw_toml in cases:
                with self.subTest(order=label):
                    cfg_path = Path(tmp) / f"{label}.toml"
                    cfg_path.write_text(raw_toml, encoding="utf-8")
                    expected = tomllib.loads(raw_toml)
                    expected["features"]["untrusted_as_tool_output"] = False
                    expected["model_providers"]["uaea_local_vllm"]["base_url"] = "http://127.0.0.1:45678/v1"
                    apply_runtime_config_overrides(
                        cfg_path, base_url="http://127.0.0.1:45678", untrusted_as_tool_output=False
                    )
                    updated_text = cfg_path.read_text(encoding="utf-8")
                    self.assertEqual(tomllib.loads(updated_text), expected)
                    self.assertEqual(
                        tomllib.loads(updated_text)["example"],
                        [{"title": "keep", "settings": {"enabled": True, "nested": {"depth": 2}}}],
                    )

    def test_config_toml_overrides_replace_cli_dash_c_and_support_v0_177(self):
        from h3_context_characterization import apply_runtime_config_overrides, parse_codex_version, write_config
        self.assertEqual(parse_codex_version("codex-cli 0.170.0"), (0, 170, 0))
        self.assertEqual(parse_codex_version("codex-cli 0.177.0"), (0, 177, 0))
        self.assertIsNone(parse_codex_version("invalid-version"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "codex-home"
            write_config(home, "http://127.0.0.1:8003", 65536, model="bolt-74b", n1x=True)
            cfg_path = home / "config.toml"
            cfg_path.write_text(
                'model_instructions_file = "/tmp/persona.txt"\n'
                + cfg_path.read_text(encoding="utf-8")
                + 'request_max_retries = 0\nhttp_headers = { "X-UAEA-Session" = "tok" }\n',
                encoding="utf-8",
            )
            applied = apply_runtime_config_overrides(
                cfg_path, base_url="http://127.0.0.1:45678", untrusted_as_tool_output=False
            )
            parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model_instructions_file"], "/tmp/persona.txt")
            self.assertIs(parsed["features"]["untrusted_as_tool_output"], False)
            self.assertEqual(parsed["model_providers"]["uaea_local_vllm"]["base_url"], "http://127.0.0.1:45678/v1")
            self.assertEqual(parsed["model_providers"]["uaea_local_vllm"]["request_max_retries"], 0)
            self.assertEqual(parsed["model_providers"]["uaea_local_vllm"]["http_headers"]["X-UAEA-Session"], "tok")
            self.assertEqual(applied["features.untrusted_as_tool_output"], False)
            self.assertEqual(applied["model_providers.uaea_local_vllm.base_url"], "http://127.0.0.1:45678/v1")

            codex = root / "bin" / "codex"
            codex.parent.mkdir(parents=True)
            codex.write_bytes(b"fake-codex")
            app = repl.InteractiveAppServer(
                codex=codex,
                codex_home=home,
                workspace=root / "ws",
                base_url="http://127.0.0.1:8003",
                adapter=repl.build_interactive_adapter(root / "ws"),
                events_path=root / "app-server-events.jsonl",
                stderr_path=root / "stderr.log",
                turn_timeout=30,
                model="bolt-74b",
                research_package={"tag": "rust-v0.177.0", "target": "aarch64-unknown-linux-musl"},
            )
            try:
                with patch("harness.version_manifest.current_platform", return_value="linux-aarch64"), \
                        patch("harness.version_manifest.verify_binary_platform"), \
                        patch.object(repl.subprocess, "check_output", return_value="codex-cli 0.177.0"), \
                        patch.object(repl.subprocess, "Popen", side_effect=OSError("synthetic spawn")) as spawn:
                    with self.assertRaisesRegex(OSError, "synthetic spawn"):
                        app.start()
                argv = spawn.call_args.args[0]
                self.assertEqual(argv, [str(codex), "app-server", "--stdio"])
                self.assertNotIn("-c", argv)
                self.assertNotIn("--config", argv)
                live_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertIs(live_cfg["features"]["untrusted_as_tool_output"], False)
                self.assertEqual(
                    live_cfg["model_providers"]["uaea_local_vllm"]["base_url"],
                    f"{app._history_bridge.base_url}/v1",
                )
            finally:
                app.close()

            # Older < 0.170.0 research_package remains refused
            old_app = repl.InteractiveAppServer(
                codex=codex,
                codex_home=home,
                workspace=root / "ws",
                base_url="http://127.0.0.1:8003",
                adapter=repl.build_interactive_adapter(root / "ws"),
                events_path=root / "old-events.jsonl",
                stderr_path=root / "old-stderr.log",
                turn_timeout=30,
                model="bolt-74b",
                research_package={"tag": "rust-v0.163.0", "target": "aarch64-unknown-linux-musl"},
            )
            try:
                with patch("harness.version_manifest.current_platform", return_value="linux-aarch64"), \
                        patch("harness.version_manifest.verify_binary_platform"), \
                        patch.object(repl.subprocess, "check_output", return_value="codex-cli 0.163.0"):
                    with self.assertRaisesRegex(RuntimeError, "Unsupported source-tagged research Harness"):
                        old_app.start()
            finally:
                old_app.close()

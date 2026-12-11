"""Cloud research contract tests. The upstream is an isolated CPU HTTP responder."""
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from research.colab_goal import archive_run, capture, preflight, run, service
from research.goal_view_condition import verify_captured_turn
from research.goal_continuity_session import app_for, ContinuityJournal


class CloudTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_profile_does_not_allow_local_endpoints_or_weaker_guards(self):
        for field, value in (("base_url", "http://127.0.0.1:8003"), ("hot_root", "/tmp"),
                             ("requests_per_turn", 0), ("minimum_free_vram_mib", 1),
                             ("projection_override", "")):
            with self.subTest(field=field):
                p = self.root / "profile.json"
                p.write_text(json.dumps({**preflight.DEFAULT, field: value}))
                with patch.object(preflight, "HOT", self.root), self.assertRaises(ValueError):
                    preflight.profile(p)

    def test_hot_mount_and_path_boundaries(self):
        with patch.object(preflight, "HOT", self.root):
            p = self.root / "work"
            self.assertEqual(preflight.hot_path(p), p)
            (self.root / "alias").symlink_to("/tmp")
            for path in (self.root / "alias", Path("/content/drive/MyDrive")):
                with self.assertRaises(ValueError):
                    preflight.hot_path(path)
            for mount in ("fuse.drive rw", "ext4 rw,noexec"):
                with patch.object(preflight.subprocess, "check_output", return_value=mount):
                    with self.assertRaises(ValueError):
                        preflight.hot_path(p)

    def test_x86_start_argv_provenance_isolation_and_tool_contract(self):
        import h3_harness_interactive_repl as repl
        with ContinuityJournal(self.root / "goal", create=True) as journal:
            app = app_for(journal, self.root, self.root / "adapter/sandbox", "http://127.0.0.1:8100",
                          codex=self.root / "pkg/bin/codex", model="bolt-goal-g4", research_isolation=True,
                          research_package={"tag": "rust-v0.170.0", "target": "x86_64-unknown-linux-musl"})
            self.assertEqual({t["name"] for t in app.adapter.dynamic_tools()}, {"read_section", "goal_hypothesis"})
            config = tomllib.loads((app.codex_home / "config.toml").read_text())
            self.assertEqual(config["model_auto_compact_token_limit"], 49152)
            self.assertEqual(config["web_search"], "disabled")
            for feature in ("goals", "memories", "multi_agent", "multi_agent_v2", "view_image", "shell_tool", "unified_exec"):
                self.assertIs(config["features"][feature], False)
            try:
                with patch("harness.version_manifest.current_platform", return_value="linux-x86_64"), \
                        patch("harness.version_manifest.verify_binary_platform"), \
                        patch.object(repl.subprocess, "check_output", return_value="codex-cli 0.170.0"), \
                        patch.object(repl.subprocess, "Popen", side_effect=OSError("synthetic spawn boundary")) as spawn:
                    with self.assertRaisesRegex(OSError, "synthetic spawn"):
                        app.start()
                argv = spawn.call_args.args[0]
                record = json.loads((self.root / "harness-versions.jsonl").read_text())
                updated_config = tomllib.loads((app.codex_home / "config.toml").read_text())
                self.assertEqual(argv, [str(app.codex), "app-server", "--stdio"])
                self.assertNotIn("-c", argv)
                self.assertNotIn("--config", argv)
                self.assertIs(updated_config["features"]["untrusted_as_tool_output"], False)
                self.assertEqual(
                    updated_config["model_providers"]["uaea_local_vllm"]["base_url"],
                    f"{app._history_bridge.base_url}/v1",
                )
                self.assertEqual(record["startup_cli_overrides"], [])
                self.assertIs(record["config_toml_overrides"]["features.untrusted_as_tool_output"], False)
                self.assertEqual(
                    record["config_toml_overrides"]["model_providers.uaea_local_vllm.base_url"],
                    f"{app._history_bridge.base_url}/v1",
                )
                self.assertFalse(record["untrusted_as_tool_output"])
                self.assertEqual(record["research_package"]["target"], "x86_64-unknown-linux-musl")
            finally:
                app.close()

    def test_real_http_on_off_preserves_history_and_refuses_over_budget(self):
        bodies = []
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            def log_message(self, *args):
                pass
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        worker = threading.Thread(target=upstream.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        history = [{"role": "user", "content": "keep ordinary user words"},
                   {"type": "function_call", "name": "goal_hypothesis", "call_id": "past", "arguments": "{}"},
                   {"type": "function_call_output", "call_id": "past", "output": '{"ok":true}'}]
        tools = [{"type": "function", "name": "read_section"}]
        request = {"input": history, "tools": tools}
        for i, arm in enumerate(("on", "off")):
            folder = self.root / arm
            folder.mkdir()
            bridge = capture.CloudBridge("http://127.0.0.1:" + str(upstream.server_port), arm=arm,
                     cfg={**preflight.DEFAULT, "requests_per_turn": 1}, admission=lambda: None,
                     journal_path=folder / "provider-history-decisions.jsonl", audit_path=folder / "model-http-audit.jsonl")
            view = {"heads": [{"candidate_id": "cpu-candidate", "hypothesis": "keep this direction"}]}
            bridge.set_runtime_context({
                "uaea.semantic_state_projection": {"kind": "application", "value": '{"task_id":"t","effective_state_id":"s"}'},
                "uaea.goal_hypotheses": {"kind": "untrusted", "value": json.dumps(view)}}, thread_id="t", input_id="i")
            bridge.start()
            try:
                for n in range(2):
                    conn = http.client.HTTPConnection(bridge.base_url.removeprefix("http://"), timeout=5)
                    try:
                        conn.request("POST", "/v1/responses", json.dumps(request), {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        response.read()
                        self.assertEqual(response.status == 200, n == 0)
                    finally:
                        conn.close()
            finally:
                bridge.close()
            self.assertEqual(len(bodies), i + 1)
            wire = json.loads(bodies[i])
            proof, = verify_captured_turn(folder, arm)
            self.assertTrue(proof["valid"], proof)
            self.assertEqual(proof["body_sha256"], hashlib.sha256(bodies[i]).hexdigest())
            self.assertEqual(len(proof["current_xml_indices"]), int(arm == "on"))
            self.assertEqual(wire["input"][:3], history)
            self.assertEqual(wire["tools"], tools)
        a, b = map(json.loads, bodies)
        self.assertEqual(a["input"][:-1], b["input"])

    def test_g4_args_use_locked_parser_context_and_single_gpu(self):
        for gpu in ("uuid, L4, 8.9, 24576, 22000, 600", "uuid, RTX PRO 6000 Blackwell, 12.0, 97000, 50, 600"):
            with patch.object(service.subprocess, "check_output", return_value=gpu), self.assertRaises(ValueError):
                service.sample(preflight.DEFAULT)
        argv = service.launch_args(self.root, preflight.DEFAULT)
        for flag, value in (("--max-model-len", "65536"), ("--max-num-seqs", "1"), ("--port", "8100"),
                            ("--kv-cache-memory-bytes", "1073741824"), ("--reasoning-parser", "ultra_v3"),
                            ("--reasoning-parser-plugin", str(self.root / "ultra_v3_reasoning_parser.py"))):
            self.assertEqual(argv[argv.index(flag) + 1], value)

    def test_stale_heartbeat_and_wrong_owner_rejected_before_inference(self):
        s = dict(ready=True, batch="b", profile=preflight.DEFAULT, heartbeat=-100, supervisor=1,
                 supervisor_start="old", service=2, service_start="old")
        for update in ({}, {"heartbeat": service.time.monotonic()}):
            (self.root / "status.json").write_text(json.dumps({**s, **update}))
            with patch.object(service, "pid_start", return_value="different"), self.assertRaises(ValueError):
                service.check_ready(self.root, "b", preflight.DEFAULT)

    def test_seal_and_publish_failed_run_without_relabelling_it(self):
        src = self.root / "b"
        src.mkdir()
        staged = self.root / "stage"
        dest = self.root / "drive/b"
        status = {"batch": "b", "outcome": "failed", "closed": False}
        (src / "run-status.json").write_text(json.dumps(status))
        with self.assertRaises(ValueError):
            archive_run.seal(src, staged)
        (src / "cleanup.json").write_text('{"process_group_state":"absent"}')
        (src / "run-status.json").write_text(json.dumps({**status, "closed": True}))
        archive_run.seal(src, staged)
        archive_run.publish(staged, dest)
        self.assertEqual(json.loads((dest / "ARCHIVED.json").read_text())["outcome"], "failed")
        with self.assertRaises(FileExistsError):
            archive_run.publish(staged, dest)

    def test_bad_material_and_batch_cannot_escape(self):
        with patch.object(preflight, "HOT", self.root):
            p = self.root / "plan.json"
            p.write_text(json.dumps({"messages": ["continue"], "materials": ["../private.txt"]}))
            with self.assertRaises(ValueError):
                run.load_plan(p)
        with self.assertRaises(ValueError):
            preflight.checked_name("../escape")

    def test_wrapped_official_layout_checks_companions_and_rejects_extras(self):
        import tarfile
        root = self.root / "release"
        root.mkdir()
        (root / "codex-package.json").write_text("{}")
        (root / "companion").write_text("payload")
        archive = self.root / "test.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(root, arcname="distribution")
        preflight.verify_distribution(archive, root)
        (root / "extra").touch()
        with self.assertRaisesRegex(ValueError, "extra"):
            preflight.verify_distribution(archive, root)

    def test_native_0170_handshake_reaches_thread_without_provider(self):
        self.exercise_native(complete=True, handshake=True)

    def test_native_0170_interruption_preserves_closed_failed_evidence(self):
        self.exercise_native(complete=False, interrupt=True)

    def test_native_0170_tool_roundtrip_with_cpu_responder(self):
        self.exercise_native(complete=True)

    def test_native_0170_upstream_incomplete_stays_archivable_and_unfinished(self):
        self.exercise_native(complete=False)

    def exercise_native(self, *, complete, interrupt=False, handshake=False):
        import os
        binary = os.environ.get("UAEA_COLAB_TEST_CODEX")
        if not binary:
            self.skipTest("set UAEA_COLAB_TEST_CODEX to a trusted native 0.170.0 executable for CPU integration")
        events_sent = []
        class Responder(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                events_sent.append(body)
                n = len(events_sent)
                if n == 1:
                    item = {"type": "function_call", "id": "item1", "call_id": "cpu-read",
                            "name": "read_section", "arguments": '{"path":"README.md","section_index":1}'}
                else:
                    item = {"type": "message", "id": "msg2", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": "CPU fixture delivered."}]}
                rid = "resp" + str(n)
                events = [{"type": "response.created", "response": {"id": rid}},
                          {"type": "response.output_item.done", "output_index": 0, "item": item},
                          {"type": "response.completed", "response": {"id": rid, "status": "completed",
                           "output": [item], "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}}]
                if not complete and n == 2:
                    events[-1]["response"].update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
                data = "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args):
                pass
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Responder)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        cfg = {**preflight.DEFAULT, "base_url": "http://127.0.0.1:" + str(upstream.server_port), "turn_timeout_seconds": 20}
        (self.root / "plan.json").write_text('{"messages":["Read the first section of README.md."]}')
        from types import SimpleNamespace
        args = SimpleNamespace(batch="cpu", arm="on", plan=self.root / "plan.json", archive=None,
                               package_root=None, profile=None, handshake=handshake)
        srv = self.root / "services/cpu"
        srv.mkdir(parents=True)
        (srv / "launch.json").write_text('{"fixture":"cpu responder"}')
        with patch.object(preflight, "HOT", self.root), patch.object(run, "HOT", self.root), \
                patch.object(run, "profile", return_value=cfg), \
                patch.object(run, "package_preflight", return_value={"binary": binary, "fixture": True}), \
                patch.object(run, "check_ready", return_value={"fixture": True}):
            if interrupt:
                with patch("research.goal_continuity_session.ContinuityApp.run_turn",
                           side_effect=run.CloudInterrupted("SIGINT")), self.assertRaises(run.CloudInterrupted):
                    run.run(args)
            elif complete:
                run.run(args)
            else:
                with self.assertRaisesRegex(ValueError, "complete answer"):
                    run.run(args)
        out = self.root / "active_run/cpu"
        status = json.loads((out / "run-status.json").read_text())
        if handshake:
            self.assertTrue(status["thread"])
            self.assertEqual((status["outcome"], status["turns"], events_sent), ("complete", [], []))
            archive_run.seal(out, self.root / "sealed")
            return
        if interrupt:
            self.assertEqual(events_sent, [])
            self.assertEqual(status["outcome"], "interrupted")
            self.assertEqual(status["turns"], [])
            archive_run.seal(out, self.root / "sealed")
            return
        self.assertEqual(len(events_sent), 2)
        self.assertEqual(status["turns"][0]["delivery_complete"], complete)
        self.assertEqual(status["outcome"], "complete" if complete else "failed")
        self.assertEqual(status["turns"][0]["answers" if complete else "partial_answers"], ["CPU fixture delivered."])
        self.assertIn("deterministic H3 document fixture", json.dumps(events_sent[-1]))
        archive_run.seal(out, self.root / "sealed")

    def test_owner_heartbeat_loss_stops_its_child_group(self):
        import os
        from research.colab_goal.service_owner import own
        # Keep the pipe open without sending any monitoring samples.
        r, w = os.pipe()
        with os.fdopen(r, "rb") as lease, os.fdopen(w, "wb"), (self.root / "pid").open("w+") as report:
            own([sys.executable, "-c", "import time; time.sleep(60)"], lease, report, ttl=.1)
            report.seek(0)
            pid = json.load(report)["pid"]
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)

    def test_install_checks_layout_v1_elf_and_resources_next_to_bin_directory(self):
        layout = {"layoutVersion": 1, "version": "0.170.0", "target": "x86_64-unknown-linux-musl",
                  "variant": "codex", "entrypoint": "bin/codex", "execServer": "bin/codex-exec-server",
                  "resourcesDir": "codex-resources", "pathDir": "codex-path"}
        fake_hashes = {}
        for name in preflight.LOCK["codex"]["files"]:
            p = self.root / name
            p.parent.mkdir(exist_ok=True)
            if name == "codex-package.json":
                p.write_text(json.dumps(layout))
            else:
                p.write_bytes(b"\x7fELF\x02\x01" + b"\0" * 12 + b"\x3e\0")
                p.chmod(0o755)
            fake_hashes[name] = preflight.sha(p)
        with patch.dict(preflight.LOCK["codex"], files=fake_hashes):
            self.assertEqual(preflight.verify_package(self.root), self.root / "bin/codex")
            (self.root / "codex-resources").rename(self.root / "bin/codex-resources")
            with self.assertRaisesRegex(ValueError, "bwrap"):
                preflight.verify_package(self.root)

    def test_only_one_cloud_service_can_own_gpu_during_model_load(self):
        with service.gpu_lease(self.root):
            with self.assertRaisesRegex(ValueError, "owns the GPU"):
                with service.gpu_lease(self.root):
                    self.fail("A second GPU owner was admitted")
        with service.gpu_lease(self.root):
            pass

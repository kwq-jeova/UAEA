"""Guard launcher CPU contracts. All writable paths, ports and processes are fixtures."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import launcher_service as api


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.svc = api.Service({"linux_root": tmp.name, "port": 14201, "conflicting_ports": [14202]},
                               self.root / "bundle", self.root / "proc")
        for p in (self.svc.records, self.svc.launch, self.svc.bundle, self.svc.proc / "net"):
            p.mkdir(parents=True)
        self.run = self.svc.records / "manual-fixture"
        self.area = self.run / "service"
        self.area.mkdir(parents=True)
        self.put(self.area / "manifest.json", {"case": "service", "supervisor": 17, "pgid": 19, "run_id": "nonce",
                                              "lifecycle_mode": "manual"})
        self.put(self.area / "ready.json", {"ready": True})
        self.put(self.run / "run-policy.json", {"mode": "manual"})
        self.put(self.run / "host-metrics.json", {"valid": True, "run_id": "nonce", "commit_limit": 30*2**30,
                                                 "commit_used": 20*2**30, "gpu_shared_usage": 2**30,
                                                 "gpu_dedicated_usage": 2*2**30})
        self.tcp()

    def put(self, path, obj):
        path.write_text(json.dumps(obj))

    def tcp(self, *ports):
        text = "table header\n"
        for n in ports:
            text += f"0: 0100007F:{n:04X} 00000000:0000 0A 0:0 00:0 0 0 0 {n}\n"
        (self.svc.proc / "net/tcp").write_text(text)

    def worker(self, *, trust=True, group=19, action=("supervise","service")):
        proc = self.svc.proc / "17"
        proc.mkdir()
        (proc / "exe").symlink_to("/usr/bin/python3" if trust else "/bin/bash")
        args = ["/usr/bin/python3", "-B", str(self.svc.controller), str(self.run), *action]
        (proc / "cmdline").write_bytes(b"\0".join(os.fsencode(x) for x in args)+b"\0")
        (proc / "stat").write_text(f"17 (Guard) S 1 {group} 3")
        (proc / "fd").mkdir()
        (proc / "fd/5").symlink_to("socket:[14201]")
        self.tcp(14201)

    def test_inactive_history_is_stopped_even_with_old_ready_files(self):
        self.assertEqual(self.svc.status()["state"], "stopped")
        self.assertFalse(self.svc.start_lock.exists())

    def test_existing_legacy_launcher_lock_is_honoured_read_only(self):
        old = self.svc.launch / ".daily-launcher-service.lock"
        old.write_bytes(b"old")
        with old.open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(self.svc.status()["state"], "starting")
            self.assertEqual(self.svc.start()["state"], "blocked")
        self.assertEqual(self.svc.status()["state"], "stopped")
        self.assertEqual(old.read_bytes(), b"old")
        self.assertFalse(self.svc.runtime_logs.exists())

    def test_unknown_or_conflicting_listener_cannot_be_acted_on(self):
        for port in self.svc.ports:
            with self.subTest(port=port), patch.object(api.subprocess, "Popen") as start:
                self.tcp(port)
                self.assertEqual(self.svc.start()["state"], "blocked")
                self.assertEqual(self.svc.stop(self.run.name)["state"], "blocked")
                start.assert_not_called()
                self.assertFalse((self.area / "cancel.json").exists())

    def test_unattributed_service_lock_blocks_start(self):
        with (self.svc.launch / "service.lock").open("wb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(self.svc.status()["state"], "blocked")

    def test_guard_smoke_or_model_load_is_not_ready(self):
        (self.area / "ready.json").unlink()
        self.worker(action=("supervise","guard_smoke_limit"))
        self.tcp()
        self.assertEqual(self.svc.status()["state"], "starting")
        self.assertFalse(self.svc.status()["stop_allowed"])

    def test_forged_interpreter_is_refused(self):
        self.worker(trust=False)
        with self.assertRaisesRegex(ValueError,"解释器"):
            self.svc.status()

    def test_stale_guard_does_not_accept_stop(self):
        self.worker()
        with patch.object(api, "verify_guard", side_effect=RuntimeError("stale")):
            with self.assertRaisesRegex(RuntimeError, "stale"):
                self.svc.stop(self.run.name)
        self.assertFalse((self.area / "cancel.json").exists())

    def test_foreign_listener_even_with_live_guard_is_blocked(self):
        self.worker(group=60)
        with patch.object(api, "verify_guard"):
            self.assertEqual(self.svc.stop(self.run.name)["state"], "blocked")
        self.assertFalse((self.area / "cancel.json").exists())

    def test_experiment_service_cannot_be_stopped_from_daily(self):
        self.worker()
        self.put(self.run / "run-policy.json", {"mode":"experiment"})
        with patch.object(api, "verify_guard"):
            self.assertFalse(self.svc.status()["stop_allowed"])

    def test_readings_and_expected_run_identity(self):
        self.worker()
        with patch.object(api, "verify_guard") as check:
            info = self.svc.status()
            self.assertEqual(info["state"], "ready")
            self.assertEqual(info["metrics"]["commit_available_bytes"], 10*2**30)
            self.assertEqual(self.svc.stop("previous-run")["state"], "blocked")
            check.assert_called_with(self.run)
        self.assertFalse((self.area / "cancel.json").exists())

    def test_stop_only_requests_guard_and_waits_for_terminal_proof(self):
        self.worker()
        def guard():
            end = time.monotonic() + 2
            while time.monotonic() < end:
                if (self.area / "cancel.json").exists():
                    self.tcp()
                    self.put(self.area / "state.json", {"done":True, "remaining":[], "guard_reason":"CONTROLLER_STOP"})
                    return
                time.sleep(.01)
        t = threading.Thread(target=guard)
        t.start()
        try:
            with patch.object(api, "verify_guard"), patch("os.kill") as kill:
                self.assertEqual(self.svc.stop(self.run.name)["state"], "stopped")
                kill.assert_not_called()
        finally:
            t.join(3)
        self.assertEqual(api.read_json(self.area / "cancel.json")["run"], self.run.name)

    def test_stop_waits_for_listener_and_lock_after_clean_receipt(self):
        self.worker()
        state = self.area / "state.json"
        receipt = {"done": True, "remaining": [], "guard_reason": "CONTROLLER_STOP"}
        with (self.svc.launch / "service.lock").open("wb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            stages = iter((lambda: self.put(state, receipt), self.tcp,
                           lambda: fcntl.flock(f, fcntl.LOCK_UN)))
            def advance(_):
                next(stages)()
            with patch.object(api, "verify_guard"), patch.object(api.time, "sleep", side_effect=advance) as sleep:
                self.assertEqual(self.svc.stop(self.run.name)["state"], "stopped")
                self.assertEqual(sleep.call_count, 3)

    def test_abnormal_terminal_receipt_stops_wait_immediately(self):
        self.worker()
        def failure(_):
            self.put(self.area / "state.json", {"done":True, "remaining":[19], "guard_reason":"WINDOWS_SENSOR_STALE"})
        with patch.object(api, "verify_guard"), patch.object(api.time, "sleep", side_effect=failure) as sleep:
            outcome = self.svc.stop(self.run.name)
            self.assertEqual(outcome["state"], "blocked")
            self.assertIn("state.json", outcome["detail"])
            sleep.assert_called_once()

    def test_missing_stop_receipt_remains_unconfirmed(self):
        self.worker()
        with patch.object(api, "verify_guard"), patch("os.killpg") as kill:
            self.assertEqual(self.svc.stop(self.run.name,wait=0)["state"], "blocked")
            kill.assert_not_called()
        self.assertTrue((self.area / "cancel.json").is_file())

    def test_start_lock_survives_the_original_wsl_command(self):
        marker = self.svc.root / "finished"
        (self.svc.bundle / "start.sh").write_text(f"sleep .6; touch '{marker}'\n")
        script = ("from launcher_service import Service; from pathlib import Path; "
                  "import json, sys; p=Path(sys.argv[1]); "
                  "s=Service({'linux_root':str(p), 'port':14201, 'conflicting_ports':[]}, "
                  "p/'bundle',p/'proc'); print(json.dumps(s.start()))")
        p = subprocess.run([sys.executable, "-B", "-c", script, str(self.root)],
                           cwd=Path(api.__file__).parent, check=True, capture_output=True)
        self.assertEqual(json.loads(p.stdout)["state"], "starting")
        self.assertEqual(self.svc.status()["state"], "starting")
        self.assertEqual(self.svc.start()["state"], "blocked")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not marker.is_file():
            time.sleep(.03)
        self.assertTrue(marker.is_file())

    def test_background_start_holds_lock_and_only_invokes_supplied_bundle(self):
        (self.svc.bundle / "start.sh").write_text('echo "cpu fixture"; sleep .35\n')
        old_log = self.svc.launch / "daily-launcher-old.log"
        old_log.write_text("archived")
        before = set(self.svc.launch.iterdir())
        # Retain a handle to reap the short CPU child in this test process.
        with patch.object(api.subprocess, "Popen", wraps=api.subprocess.Popen) as spawn:
            original = spawn._mock_wraps
            created = []
            def capture(*args, **kwargs):
                child = original(*args,**kwargs)
                created.append(child)
                return child
            spawn.side_effect = capture
            first = self.svc.start()
            self.assertEqual(first["state"], "starting")
            self.assertEqual(self.svc.start()["state"], "blocked")
            self.assertEqual(created[0].wait(timeout=3), 0)
            self.assertEqual(spawn.call_count, 1)
        log = Path(first["log"])
        directory = self.root / "runs" / "launcher-logs"
        self.assertEqual(log.parent, directory)
        self.assertEqual(set(directory.iterdir()), {log, directory / ".daily-launcher-service.lock"})
        self.assertEqual(set(self.svc.launch.iterdir()), before)
        self.assertEqual(old_log.read_text(), "archived")
        self.assertEqual(log.read_text().strip(), "cpu fixture")
        self.assertEqual(self.svc.status()["state"], "stopped")


if __name__ == "__main__":
    unittest.main()

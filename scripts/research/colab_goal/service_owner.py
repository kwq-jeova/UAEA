"""Own the service process group. EOF or a stalled supervisor releases it."""
import json
import os
import select
import signal
import subprocess
import sys
import time


def own(argv, lease, report, *, ttl=20):
    # The supervisor supplies stdout for the server log on stderr of this owner.
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=sys.stderr, start_new_session=True)
    try:
        print(json.dumps({"pid": proc.pid}), file=report, flush=True)
        while proc.poll() is None:
            ready, _, _ = select.select([lease], [], [], ttl)
            if not ready or not os.read(lease.fileno(), 4096):
                break
        return proc.poll()
    finally:
        # The leader is a direct child. Reap after releasing its entire group.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(.05)
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


if __name__ == "__main__":
    raise SystemExit(own(sys.argv[1:], sys.stdin.buffer, sys.stdout))

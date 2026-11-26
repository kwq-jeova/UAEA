"""Daily installation settings. Importing this module does not start any service."""
import json
import os
from pathlib import Path

CODE = Path(__file__).resolve().parent
REPO = CODE.parents[2]
_config_path = Path(os.environ.get("UAEA_DAILY_CONFIG", CODE / "daily.local.json")).expanduser()
if _config_path.exists() or "UAEA_DAILY_CONFIG" in os.environ:
    LOCAL = json.loads(_config_path.read_text(encoding="utf-8"))
    if not isinstance(LOCAL, dict):
        raise ValueError("Expected an object in " + str(_config_path))
else:
    LOCAL = {}

DATA = Path(os.environ.get("UAEA_RUNTIME_BASE", LOCAL.get("runtime_base", Path.home()/".local/share/uaea/daily"))).expanduser().resolve()
_harness = os.environ.get("UAEA_HARNESS_BIN", LOCAL.get("harness"))
HARNESS = Path(_harness).expanduser().resolve() if _harness else None
ADAPTER = os.environ.get("UAEA_DAILY_ADAPTER", LOCAL.get("adapter", "generic"))
if ADAPTER not in ("generic", "bolt-74b"):
    raise ValueError("Unknown Daily adapter: " + str(ADAPTER))

def launch_config():
    return json.loads((CODE/"bolt-64k-launch/isolated-launch/config.json").read_text(encoding="utf-8"))

def guarded_url(config):
    port = config["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid local service port")
    return f"http://127.0.0.1:{port}"

def read_plan():
    plan = json.loads((CODE/"plan.json").read_text(encoding="utf-8"))
    profiles = plan.pop("adapter_limits")
    plan["limits"].update(profiles[ADAPTER])
    return plan

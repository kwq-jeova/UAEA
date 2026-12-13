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
if ADAPTER not in ("generic", "bolt-74b", "gpt-oss-20b"):
    raise ValueError("Unknown Daily adapter: " + str(ADAPTER))

KNOWN_LAUNCH_BUNDLES = ("bolt-64k-launch", "bolt-64k-b1-launch")

def launch_bundle_dir():
    selected = os.environ.get("UAEA_LAUNCH_BUNDLE", LOCAL.get("launch_bundle", "bolt-64k-launch"))
    if not isinstance(selected, str) or not selected.strip():
        raise ValueError("Invalid launch bundle selector: " + repr(selected))
    selected = selected.strip()
    if selected in KNOWN_LAUNCH_BUNDLES:
        bundle = CODE / selected
    else:
        bundle = Path(selected).expanduser()
        if not bundle.is_absolute():
            raise ValueError(
                f"Unknown launch bundle {selected!r}; expected one of {KNOWN_LAUNCH_BUNDLES} or an absolute path"
            )
    cfg_path = bundle / "isolated-launch/config.json"
    if not cfg_path.is_file():
        raise ValueError(f"Launch bundle missing isolated-launch/config.json: {cfg_path}")
    return bundle

def launch_config():
    if ADAPTER == "gpt-oss-20b":
        from rtx5090d_repl import MODEL, PORT
        return {"model": MODEL, "port": PORT, "context": 32768}
    return json.loads((launch_bundle_dir() / "isolated-launch/config.json").read_text(encoding="utf-8"))

def guarded_url(config):
    port = config["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid local service port")
    return f"http://127.0.0.1:{port}"

def read_plan():
    plan = json.loads((CODE/"plan.json").read_text(encoding="utf-8"))
    profiles = plan.pop("adapter_limits")
    plan["limits"].update(profiles["generic" if ADAPTER == "gpt-oss-20b" else ADAPTER])
    return plan

"""Model-specific outbound presentation. Never changes Native input or authorization."""
from daily_paths import ADAPTER

TOOL_CALL_STOP_SEQUENCES = ("<tool_call>\n<function=", "<tool_call><function=")

def note_role():
    return "user" if ADAPTER in ("bolt-74b", "gpt-oss-20b") else "developer"

def closeout_stops():
    return TOOL_CALL_STOP_SEQUENCES if ADAPTER == "bolt-74b" else ()

"""Unit tests for REPL terminal display separation (pre-tool progress vs final [ASSISTANT] vs [未确认片段])."""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from h3_harness_interactive_repl import InteractiveAppServer


def _make_stub_app() -> InteractiveAppServer:
    app = InteractiveAppServer.__new__(InteractiveAppServer)
    app.thread_id = "thr-display"
    app.goals = SimpleNamespace(mode="off")
    app._history_bridge = None
    app._pending_agent_message = None
    return app


class ReplDisplaySeparationTests(unittest.TestCase):
    def test_pre_tool_commentary_and_blank_newlines_separated_from_final_assistant(self):
        app = _make_stub_app()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch.object(app, "_handle_tool_call", lambda _msg: print("[UAEA] tool_call")):
            for idx, note in enumerate((
                "首先获取 DXY 历史数据。\n",
                "尝试从 FRED 获取 DXY 历史数据。\n\n",
                "尝试从其他来源获取 NDX 完整日度数据。\n",
                "先尝试从 Yahoo Finance 获取 NDX 历史数据。\n",
            ), 1):
                app._handle_message({
                    "method": "item/completed",
                    "params": {"threadId": "thr-display", "turnId": "t1", "item": {"type": "agentMessage", "id": f"m{idx}", "phase": None, "text": note}},
                })
                app._handle_message({
                    "method": "item/started",
                    "params": {"threadId": "thr-display", "turnId": "t1", "item": {"type": "dynamicToolCall", "id": f"tc{idx}"}},
                })
                app._handle_message({
                    "method": "item/tool/call",
                    "params": {"threadId": "thr-display", "turnId": "t1", "callId": f"tc{idx}", "tool": "web_fetch", "arguments": {}},
                })
                app._handle_message({
                    "method": "item/completed",
                    "params": {"threadId": "thr-display", "turnId": "t1", "item": {"type": "agentMessage", "id": f"nl{idx}", "phase": None, "text": "\n"}},
                })

            final_text = "## 11 月 DXY 与 NDX 关系建模与分析结果\n完整结论文本保留原样。"
            app._handle_message({
                "method": "item/completed",
                "params": {"threadId": "thr-display", "turnId": "t1", "item": {"type": "agentMessage", "id": "mfinal", "phase": None, "text": final_text}},
            })
            app._handle_message({
                "method": "turn/completed",
                "params": {"threadId": "thr-display", "turn": {"id": "t1", "status": "completed", "items": []}},
            })

        out = buf.getvalue()
        self.assertEqual(out.count("[ASSISTANT]"), 1)
        self.assertEqual(out.count("[未确认片段"), 0)
        self.assertEqual(out.count("[进展]"), 4)
        self.assertIn("[进展] 首先获取 DXY 历史数据。", out)
        self.assertIn("[进展] 尝试从 FRED 获取 DXY 历史数据。", out)
        self.assertIn(f"\n[ASSISTANT]\n{final_text}\n", out)

    def test_interrupted_turn_flushes_as_unconfirmed_fragment_not_final_assistant(self):
        app = _make_stub_app()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._handle_message({
                "method": "item/completed",
                "params": {"threadId": "thr-display", "turnId": "t-int", "item": {"type": "agentMessage", "id": "m1", "phase": None, "text": "阶段分析正文"}},
            })
            # Completion is None (timeout / unconfirmed stop) -> must NOT swallow text, MUST tag [未确认片段 ...]
            app._report_turn_completion(None, None)

        out = buf.getvalue()
        self.assertEqual(out.count("[ASSISTANT]"), 0)
        self.assertEqual(out.count("[未确认片段 turn=t-int item=m1]"), 1)
        self.assertIn("阶段分析正文", out)
        self.assertIn("Turn is NOT confirmed stopped", out)

    def test_error_notification_flushes_as_unconfirmed_fragment(self):
        app = _make_stub_app()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._handle_message({
                "method": "item/completed",
                "params": {"threadId": "thr-display", "turnId": "t-err", "item": {"type": "agentMessage", "id": "m-err", "phase": None, "text": "错误前片段"}},
            })
            app._handle_message({
                "method": "error",
                "params": {"threadId": "thr-display", "error": {"message": "stream broken"}},
            })

        out = buf.getvalue()
        self.assertEqual(out.count("[ASSISTANT]"), 0)
        self.assertIn("[未确认片段 turn=t-err item=m-err]", out)
        self.assertIn("错误前片段", out)


if __name__ == "__main__":
    unittest.main()

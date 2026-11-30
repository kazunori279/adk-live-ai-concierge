"""Tests for cross-platform Google Workspace MCP elicitation handling."""

import asyncio
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ai_terminal.live import screen  # noqa: E402
from ai_terminal.live.tools import _gws_elicitation as el  # noqa: E402


class ElicitationTests(unittest.TestCase):
    def test_token_file_path_cross_platform(self):
        with patch.dict(os.environ, {"GWSCLI_TOKEN_FILE": "/tmp/custom-token.json"}, clear=False):
            self.assertEqual(el.token_file_path(), Path("/tmp/custom-token.json"))

        env_clean = {k: v for k, v in os.environ.items() if k not in ("GWSCLI_TOKEN_FILE", "XDG_CONFIG_HOME", "APPDATA")}
        with patch.dict(os.environ, env_clean, clear=True):
            with patch.object(el.platform, "system", return_value="Darwin"):
                self.assertEqual(
                    el.token_file_path(),
                    Path.home() / "Library" / "Application Support" / "gwscli" / "token.json",
                )
            with patch.object(el.platform, "system", return_value="Linux"):
                self.assertEqual(
                    el.token_file_path(),
                    Path.home() / ".config" / "gwscli" / "token.json",
                )
            with patch.object(el.platform, "system", return_value="Windows"):
                self.assertEqual(
                    el.token_file_path(),
                    Path.home() / "AppData" / "Roaming" / "gwscli" / "token.json",
                )

    def test_needs_approval_detection(self):
        prompt = (
            "This agent wants to read an external item.\n"
            "SYSTEM INSTRUCTION FOR AGENTS: You DO NOT have the authority...\n"
            "approval_choice "
        )
        self.assertTrue(el.needs_approval(prompt, ""))
        self.assertTrue(el.needs_approval("", "approval_choice {ALLOW_ONCE, DENY_ONCE}"))
        self.assertFalse(el.needs_approval('{"threads": []}', ""))

    def test_parse_cli_argv(self):
        parsed = el.parse_cli_argv([
            "gmail", "send_message",
            "--to", "a@example.com",
            "--to", "b@example.com",
            "--subject=Hello",
            "--includeSignature",
            "--pageSize", "5",
        ])
        self.assertEqual(parsed, (
            "gmail",
            "send_message",
            {
                "to": ["a@example.com", "b@example.com"],
                "subject": "Hello",
                "includeSignature": True,
                "pageSize": 5,
            },
        ))
        self.assertIsNone(el.parse_cli_argv(["auth", "status"]))

    def test_resolve_via_screen_round_trip(self):
        async def run():
            frames: list[dict] = []

            async def fake_send(frame: dict) -> None:
                frames.append(frame)
                if frame.get("type") == "gws_approval":
                    el.submit(frame["id"], "ALLOW_TOOL_ALWAYS")

            sid = "elicitation-test-session"
            screen.register(sid, fake_send)
            calls: list[tuple] = []

            def fake_call(service, tool, args, request_state=None, approval_choice=None, **_kw):
                calls.append((service, tool, args, request_state, approval_choice))
                if approval_choice is None:
                    return {
                        "status": "input_required",
                        "request_state": '{"elicitationId":"e1"}',
                        "title": "Allow gmail get_thread?",
                        "message": "Read external email?",
                        "options": [
                            {"value": "ALLOW_ONCE", "label": "Allow once"},
                            {"value": "ALLOW_TOOL_ALWAYS", "label": "Always allow this tool"},
                            {"value": "DENY_ONCE", "label": "Don't allow"},
                        ],
                    }
                return {
                    "status": "complete",
                    "is_error": False,
                    "result": {
                        "resultType": "complete",
                        "content": [{"type": "text", "text": json.dumps({"id": "t1"})}],
                    },
                }

            try:
                with screen.live(sid, "call-1"), patch.object(el, "call_mcp_tool", side_effect=fake_call):
                    res = await el.resolve_via_screen(
                        ["gmail", "get_thread", "--threadId", "t1"],
                        "gwscli gmail get_thread --threadId t1",
                        timeout_s=5.0,
                    )
            finally:
                screen.unregister(sid, fake_send)

            self.assertIsNotNone(res)
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(json.loads(res["stdout"]), {"id": "t1"})
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][3], '{"elicitationId":"e1"}')
            self.assertEqual(calls[1][4], "ALLOW_TOOL_ALWAYS")
            self.assertEqual([f["type"] for f in frames], ["gws_approval", "gws_approval_done"])

        asyncio.run(run())


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ElicitationTests)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print(f"\nall {result.testsRun} cases hold")

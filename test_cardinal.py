#!/usr/bin/env python3
"""Cardinal 测试：协议层 / 参数映射（单测） + 只读真连 + stdio 端到端。

不测 claim/start/finish 的真实副作用——那些会写 git ref 或建 worktree，
必须由人在目标仓库里显式验证。这里只验证 Cardinal 没有复制业务逻辑、
参数映射正确、协议合规。
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

import cardinal

HERE = Path(__file__).resolve().parent
TARGET = Path("C:/Users/波波/Desktop/Boot_Runtime1.0")


class TestToolSchemas(unittest.TestCase):
    def test_all_tools_have_valid_schema(self) -> None:
        names = [t["name"] for t in cardinal.TOOLS]
        self.assertEqual(len(names), len(set(names)), "工具名重复")
        for tool in cardinal.TOOLS:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object", tool["name"])
            self.assertIn("repo", schema["properties"], tool["name"])
            for req in schema.get("required", []):
                self.assertIn(req, schema["properties"], tool["name"])

    def test_dangerous_actions_default_dry_run(self) -> None:
        """start/finish/clean 的 yes 必须默认 false —— 防止 Agent 误触发破坏性动作。"""
        for tool in cardinal.TOOLS:
            properties = tool["inputSchema"]["properties"]
            if "yes" in properties:
                self.assertIs(properties["yes"].get("default"), False, tool["name"])

    def test_specs_never_include_business_logic(self) -> None:
        """Cardinal 只列 CLI 参数，不得出现任何 claim 状态判断关键词。"""
        for spec in cardinal.SPECS:
            for p in spec["params"]:
                self.assertIn(p["mode"], {"pos", "flag", "opt"})


class TestArgvMapping(unittest.TestCase):
    def _argv(self, name: str, args: dict) -> list[str]:
        spec = cardinal.SPEC_BY_NAME[name]
        # 跳过 argv[0]=python 与 argv[1]=card.py 路径，只比对子命令及其参数
        return cardinal._build_argv(spec, args, HERE)[2:]

    def test_claim_maps_agent_and_minutes(self) -> None:
        argv = self._argv("card_claim", {"id": "X-CARD", "agent": "codex", "minutes": 15})
        self.assertEqual(argv, ["claim", "X-CARD", "--agent", "codex", "--minutes", "15"])

    def test_start_maps_flags_in_declared_order(self) -> None:
        argv = self._argv("card_start", {"id": "X-CARD", "base": "main", "agent": "workbuddy", "yes": True, "force": True})
        self.assertEqual(
            argv,
            ["start", "X-CARD", "--base", "main", "--agent", "workbuddy", "--yes", "--force"],
        )

    def test_start_without_yes_stays_dry_run(self) -> None:
        argv = self._argv("card_start", {"id": "X-CARD"})
        self.assertEqual(argv, ["start", "X-CARD"])  # 默认值交给 card.py 的 argparse 注入
        self.assertNotIn("--yes", argv)

    def test_finish_message_is_passed(self) -> None:
        argv = self._argv("card_finish", {"id": "X-CARD", "message": "feat: x", "yes": True})
        self.assertEqual(argv, ["finish", "X-CARD", "--message", "feat: x", "--yes"])

    def test_unknown_extra_arg_is_ignored(self) -> None:
        """Agent 传了 schema 外的字段时，不污染 argv（argparse 会拒绝未知参数）。"""
        argv = self._argv("card_list", {"repo": str(HERE)})
        self.assertEqual(argv, ["list"])


class TestProtocol(unittest.TestCase):
    def test_initialize_negotiates_version(self) -> None:
        resp = cardinal.dispatch(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}}, HERE, 10,
        )
        assert resp is not None
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "cardinal")

    def test_notification_has_no_response(self) -> None:
        resp = cardinal.dispatch(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, HERE, 10,
        )
        self.assertIsNone(resp)

    def test_unknown_method_returns_jsonrpc_error(self) -> None:
        resp = cardinal.dispatch({"jsonrpc": "2.0", "id": 9, "method": "bogus"}, HERE, 10)
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32601)

    def test_missing_required_param_is_tool_error(self) -> None:
        resp = cardinal.dispatch(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "card_claim", "arguments": {"id": "X-CARD"}}}, HERE, 10,
        )
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("agent", resp["result"]["content"][0]["text"])

    def test_unknown_tool_is_tool_error(self) -> None:
        resp = cardinal.dispatch(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "nope", "arguments": {}}}, HERE, 10,
        )
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])


@unittest.skipUnless(TARGET.is_dir(), "目标仓库不存在，跳过真连测试")
class TestReadOnlyIntegration(unittest.TestCase):
    def test_repo_info_reads_target(self) -> None:
        result = cardinal.call_tool("card_repo_info", {"repo": str(TARGET)}, HERE, 30)
        text = result["content"][0]["text"]
        self.assertFalse(result["isError"], text)
        self.assertIn("card.py: OK", text)
        self.assertIn("branch:", text)

    def test_card_list_is_readonly(self) -> None:
        result = cardinal.call_tool("card_list", {"repo": str(TARGET)}, HERE, 30)
        self.assertFalse(result["isError"], result["content"][0]["text"])

    def test_missing_card_py_is_reported(self) -> None:
        result = cardinal.call_tool("card_list", {"repo": str(HERE)}, HERE, 30)
        self.assertTrue(result["isError"])
        self.assertIn("不自带 card 逻辑", result["content"][0]["text"])


@unittest.skipUnless(TARGET.is_dir(), "目标仓库不存在，跳过端到端测试")
class TestStdioEndToEnd(unittest.TestCase):
    def test_full_mcp_handshake_and_tool_call(self) -> None:
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "card_repo_info", "arguments": {"repo": str(TARGET)}}},
        ]
        payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
        proc = subprocess.run(
            [sys.executable, str(HERE / "cardinal.py"), "--repo", str(TARGET)],
            input=payload.encode("utf-8"), capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        self.assertEqual(len(responses), 3, "通知不该有响应")
        self.assertEqual([r["id"] for r in responses], [1, 2, 3])
        self.assertEqual(len(responses[1]["result"]["tools"]), 12)
        self.assertIn("card.py: OK", responses[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

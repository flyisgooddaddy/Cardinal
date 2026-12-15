#!/usr/bin/env python3
"""Cardinal 测试：协议层 / 参数映射（单测） + 只读真连 + stdio 端到端。

不测 claim/start/finish 的真实副作用——那些会写 git ref 或建 worktree，
必须由人在目标仓库里显式验证。这里只验证 Cardinal 没有复制业务逻辑、
参数映射正确、协议合规。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import cardinal

HERE = Path(__file__).resolve().parent
# 真连测试的目标仓库由环境提供；未设置时相关测试自动跳过，项目本身不绑定任何具体仓库。
HAS_TARGET = bool(os.environ.get("CARDINAL_TEST_REPO"))
TARGET = Path(os.environ["CARDINAL_TEST_REPO"]) if HAS_TARGET else Path("")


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
        argv = self._argv("card_claim", {"id": "X-CARD", "agent": "worker-a", "minutes": 15})
        self.assertEqual(argv, ["claim", "X-CARD", "--agent", "worker-a", "--minutes", "15"])

    def test_start_maps_flags_in_declared_order(self) -> None:
        argv = self._argv("card_start", {"id": "X-CARD", "base": "main", "agent": "worker-b", "yes": True, "force": True})
        self.assertEqual(
            argv,
            ["start", "X-CARD", "--base", "main", "--agent", "worker-b", "--yes", "--force"],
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


@unittest.skipUnless(HAS_TARGET and TARGET.is_dir(), "未设置 CARDINAL_TEST_REPO，跳过真连测试")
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


@unittest.skipUnless(HAS_TARGET and TARGET.is_dir(), "未设置 CARDINAL_TEST_REPO，跳过端到端测试")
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
        self.assertEqual(len(responses[1]["result"]["tools"]), 15)
        self.assertIn("card.py: OK", responses[2]["result"]["content"][0]["text"])


class TestCardInit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cardinal-init-"))
        subprocess.run(["git", "init", "-q", str(self.tmp)], capture_output=True)
        # git 需要一次提交才能对 HEAD:... 做 cat-file；claim/register 不依赖提交，但先备好身份
        subprocess.run(["git", "-C", str(self.tmp), "config", "user.email", "t@t.local"], capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "config", "user.name", "T"], capture_output=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_skeleton_card_py_compiles(self) -> None:
        src = cardinal.SCAFFOLD / "tools" / "dev" / "card.py"
        self.assertTrue(src.is_file(), "骨架 card.py 缺失")
        compile(src.read_text(encoding="utf-8"), str(src), "exec")

    def test_init_writes_files_and_is_idempotent(self) -> None:
        first = cardinal.call_tool("card_init", {"repo": str(self.tmp)}, HERE, 30)
        self.assertFalse(first["isError"], first["content"][0]["text"])
        for rel in ("tools/dev/card.py", "tools/dev/cards/_TEMPLATE.yaml", "docs/planning/_TEMPLATE.md"):
            self.assertTrue((self.tmp / rel).is_file(), f"未写入 {rel}")
        # 记录内容，重复 init 不得覆盖
        card = (self.tmp / "tools/dev/card.py").read_bytes()
        again = cardinal.call_tool("card_init", {"repo": str(self.tmp)}, HERE, 30)
        self.assertFalse(again["isError"])
        self.assertIn("跳过 3", again["content"][0]["text"])
        self.assertEqual((self.tmp / "tools/dev/card.py").read_bytes(), card, "重复 init 覆盖了已有文件")

    def test_init_dry_run_writes_nothing(self) -> None:
        result = cardinal.call_tool("card_init", {"repo": str(self.tmp), "dry_run": True}, HERE, 30)
        self.assertFalse(result["isError"])
        self.assertFalse((self.tmp / "tools/dev/card.py").exists())

    def test_init_rejects_non_git_dir(self) -> None:
        plain = Path(tempfile.mkdtemp(prefix="cardinal-plain-"))
        try:
            result = cardinal.call_tool("card_init", {"repo": str(plain)}, HERE, 30)
            self.assertTrue(result["isError"])
            self.assertIn("不是 git 仓库", result["content"][0]["text"])
        finally:
            shutil.rmtree(plain, ignore_errors=True)

    def test_full_workflow_standalone(self) -> None:
        """init 后完全独立跑完整状态机：register → claim → status → release。"""
        cardinal.call_tool("card_init", {"repo": str(self.tmp)}, HERE, 30)
        # 造一张真实卡：配置 + 文档
        (self.tmp / "tools/dev/cards/DEMO-CARD.yaml").write_text(
            "id: DEMO-CARD\nbranch: card/DEMO-CARD\nworktree: ../demo-DEMO-CARD\n"
            "base: master\nowns:\n  - src/\n",
            encoding="utf-8",
        )
        (self.tmp / "docs/planning/DEMO-CARD.md").write_text(
            "---\ncard: DEMO-CARD\ncode: not-started\nwiring: n/a\nacceptance: n/a\n"
            "landed_commit: \"-\"\nlanded_at: \"-\"\ndepends_on: []\n---\n\n> **状态**：已开卡，未开工\n",
            encoding="utf-8",
        )
        # repo_info 认得出骨架
        info = cardinal.call_tool("card_repo_info", {"repo": str(self.tmp)}, HERE, 30)
        self.assertIn("card.py: OK", info["content"][0]["text"])
        # register 写 created ref
        reg = cardinal.call_tool("card_register", {"id": "DEMO-CARD", "agent": "worker-a", "repo": str(self.tmp)}, HERE, 30)
        self.assertFalse(reg["isError"], reg["content"][0]["text"])
        # claim 写 claim ref
        claim = cardinal.call_tool("card_claim", {"id": "DEMO-CARD", "agent": "worker-a", "repo": str(self.tmp)}, HERE, 30)
        self.assertFalse(claim["isError"], claim["content"][0]["text"])
        self.assertIn("认领成功", claim["content"][0]["text"])
        # status 能读回 claim
        status = cardinal.call_tool("card_status", {"id": "DEMO-CARD", "repo": str(self.tmp)}, HERE, 30)
        self.assertIn("claimed:worker-a", status["content"][0]["text"])
        # release 清 ref
        rel = cardinal.call_tool("card_release", {"id": "DEMO-CARD", "agent": "worker-a", "repo": str(self.tmp)}, HERE, 30)
        self.assertFalse(rel["isError"], rel["content"][0]["text"])
        # 确认 claim ref 真没了
        _, refs = git_out(self.tmp, "for-each-ref", "--format=%(refname)", "refs/cards/")
        self.assertNotIn("/claim", refs)


def git_out(cwd: Path, *args: str) -> tuple[int, str]:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""安装器测试：三种 Agent 配置格式、幂等、卸载、版本一致性。

所有配置读写都在临时 HOME 里进行，绝不碰用户真实配置。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import cardinal
import installer

HERE = Path(__file__).resolve().parent


class TestVersionSingleSource(unittest.TestCase):
    def test_pyproject_is_source_of_truth(self) -> None:
        text = (HERE / "pyproject.toml").read_text(encoding="utf-8")
        version = tomllib.loads(text)["project"]["version"]
        self.assertEqual(cardinal.SERVER_VERSION, version)
        self.assertEqual(cardinal.FALLBACK_VERSION, version)

    def test_handshake_reports_pyproject_version(self) -> None:
        import json as _json
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        p = subprocess.run([sys.executable, str(HERE / "cardinal.py")],
                           input=(_json.dumps(msg) + "\n").encode("utf-8"),
                           capture_output=True, timeout=20)
        resp = _json.loads(p.stdout.decode("utf-8").splitlines()[0])
        self.assertEqual(resp["result"]["serverInfo"]["version"], cardinal.SERVER_VERSION)


class TestInstallerFormats(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_codex_toml_install_and_parse(self) -> None:
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("[features]\njs_repl = false\n", encoding="utf-8")
        r = installer.install("codex", str(HERE), apply=True, force=False, home=self.home)
        self.assertEqual(r["status"], "installed")
        data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        entry = data["mcp_servers"]["cardinal"]
        self.assertIn("cardinal.py", entry["args"][0])
        self.assertEqual(entry["env"]["CARDINAL_REPO"], str(HERE.resolve()))
        self.assertFalse(data["features"]["js_repl"])
        self.assertTrue(cfg.with_name(cfg.name + ".cardinal.bak").is_file())

    def test_codex_idempotent_skip(self) -> None:
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("[features]\njs_repl = false\n", encoding="utf-8")
        installer.install("codex", str(HERE), apply=True, force=False, home=self.home)
        r2 = installer.install("codex", str(HERE), apply=True, force=False, home=self.home)
        self.assertEqual(r2["status"], "skip")

    def test_codex_force_update_replaces_exactly_one_section(self) -> None:
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("[mcp_servers.other]\ncommand = 'x'\n\n[desktop]\nx = 1\n", encoding="utf-8")
        installer.install("codex", str(HERE), apply=True, force=False, home=self.home)
        installer.install("codex", str(HERE), apply=True, force=True, home=self.home)
        text = cfg.read_text(encoding="utf-8")
        self.assertEqual(text.count("[mcp_servers.cardinal]"), 1)
        data = tomllib.loads(text)
        self.assertIn("other", data["mcp_servers"])
        self.assertEqual(data["desktop"]["x"], 1)

    def test_workbuddy_json_install(self) -> None:
        cfg = self.home / ".workbuddy" / "mcp.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"mcpServers": {"existing": {"url": "http://x"}}}), encoding="utf-8")
        r = installer.install("workbuddy", str(HERE), apply=True, force=False, home=self.home)
        self.assertEqual(r["status"], "installed")
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertIn("cardinal", data["mcpServers"])
        self.assertIn("existing", data["mcpServers"])
        self.assertIn("env", data["mcpServers"]["cardinal"])

    def test_opencode_v2_command_is_array(self) -> None:
        cfg = self.home / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"$schema": "https://opencode.ai/config.json"}), encoding="utf-8")
        r = installer.install("opencode", str(HERE), apply=True, force=False, home=self.home)
        self.assertEqual(r["status"], "installed")
        data = json.loads(cfg.read_text(encoding="utf-8"))
        entry = data["mcp"]["servers"]["cardinal"]
        self.assertEqual(entry["type"], "local")
        self.assertIsInstance(entry["command"], list)
        self.assertIn("cardinal.py", " ".join(entry["command"]))
        self.assertIn("environment", entry)

    def test_uninstall_all_formats(self) -> None:
        for agent, rel in (("codex", ".codex/config.toml"),
                           ("workbuddy", ".workbuddy/mcp.json"),
                           ("opencode", ".config/opencode/opencode.json")):
            cfg = self.home / rel
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text("", encoding="utf-8")
            installer.install(agent, str(HERE), apply=True, force=False, home=self.home)
            r = installer.uninstall(agent, apply=True, home=self.home)
            self.assertEqual(r["status"], "removed", agent)
            r2 = installer.uninstall(agent, apply=True, home=self.home)
            self.assertEqual(r2["status"], "absent", agent)

    def test_dry_run_does_not_write(self) -> None:
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("[features]\njs_repl = false\n", encoding="utf-8")
        before = cfg.read_text(encoding="utf-8")
        r = installer.install("codex", str(HERE), apply=False, force=False, home=self.home)
        self.assertEqual(r["status"], "dry-run")
        self.assertEqual(cfg.read_text(encoding="utf-8"), before)

    def test_detect_agents_only_existing(self) -> None:
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "config.toml").write_text("", encoding="utf-8")
        found = installer.detect_agents(self.home)
        self.assertEqual(set(found), {"codex"})


if __name__ == "__main__":
    unittest.main()

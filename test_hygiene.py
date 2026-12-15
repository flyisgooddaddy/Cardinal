"""hygiene 模块测试：分层判定 / 红区拒绝 / dry-run / 隔离区可逆。

全程用临时 git 仓库，绝不碰真实项目文件。
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import hygiene


def _mk_repo(tmp: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(tmp), "config", "user.email", "t@x"], capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "config", "user.name", "T"], capture_output=True)
    (tmp / "seed.txt").write_text("seed", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp), "add", "."], capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "commit", "-qm", "init"], capture_output=True)
    return tmp


class TestClassify(unittest.TestCase):
    def test_green_artifacts(self) -> None:
        for rel in ("src-tauri/target", "node_modules", "dist", "dist-portable-win",
                    ".venv", "target", "src/util/__pycache__", "docs/cache/app.log"):
            self.assertEqual(hygiene.classify(rel)[0], "green", rel)

    def test_absolute_red_including_nested(self) -> None:
        for rel in (".git", ".git/objects", ".workbuddy", ".workbuddy/cards",
                    ".workbuddy/node_modules", "workspace", "workspace/x/__pycache__"):
            self.assertEqual(hygiene.classify(rel)[0], "red", rel)

    def test_source_red_but_cache_green(self) -> None:
        self.assertEqual(hygiene.classify("src/main.ts")[0], "red")
        self.assertEqual(hygiene.classify("src/main.ts")[1].find("受保护") >= 0, True)
        self.assertEqual(hygiene.classify("src/__pycache__")[0], "green")
        self.assertEqual(hygiene.classify("plugins/memory/server.py")[0], "red")

    def test_unknown_is_conservative(self) -> None:
        self.assertEqual(hygiene.classify("mystery/file.bin")[0], "unknown")


class TestScanReadOnly(unittest.TestCase):
    def test_scan_is_read_only_and_tiers(self) -> None:
        tmp = _mk_repo(Path(tempfile.mkdtemp(prefix="hyg-scan-")))
        (tmp / "node_modules").mkdir()
        (tmp / "node_modules" / "x").write_bytes(b"x" * 4096)
        (tmp / "src-tauri" / "target" / "debug").mkdir(parents=True)
        (tmp / "src-tauri" / "target" / "debug" / "bin").write_bytes(b"b" * 8192)
        (tmp / ".workbuddy").mkdir()
        (tmp / ".workbuddy" / "truth.md").write_text("T", encoding="utf-8")

        before = sorted(str(p.relative_to(tmp)) for p in tmp.rglob("*"))
        rep = hygiene.scan(tmp)
        after = sorted(str(p.relative_to(tmp)) for p in tmp.rglob("*"))

        self.assertTrue(rep["ok"])
        self.assertEqual(before, after, "scan 不得改动任何文件")
        rels = [g["rel"] for g in rep["green"]]
        self.assertIn("node_modules", rels)
        self.assertIn("src-tauri/target", rels, "Rust target 是体积大头，必须扫到")
        self.assertNotIn(".workbuddy", rels)
        self.assertIn(".workbuddy", rep["red"]["paths"])
        self.assertGreaterEqual(rep["green_total_mb"], 0.0)

    def test_scan_lists_worktrees_without_deleting(self) -> None:
        tmp = _mk_repo(Path(tempfile.mkdtemp(prefix="hyg-wt-")))
        rep = hygiene.scan(tmp)
        self.assertTrue(rep["ok"])
        self.assertGreaterEqual(rep["worktree_count"], 1)
        self.assertIsInstance(rep["yellow"], list)
        # format_scan 必须能渲染扫描结果（曾因 yellow 字段名不一致 KeyError）
        text = hygiene.format_scan(rep)
        self.assertIn("GREEN", text)
        self.assertIn("YELLOW", text)
        self.assertIn("RED", text)

    def test_format_scan_with_yellow_worktree(self) -> None:
        # 造一个真 worktree 确保 yellow 非空且字段完整
        tmp = _mk_repo(Path(tempfile.mkdtemp(prefix="hyg-yellow-")))
        wt = tmp.parent / (tmp.name + "-wt")
        subprocess.run(["git", "-C", str(tmp), "worktree", "add", "-q", str(wt), "-b", "card/DEMO"],
                       capture_output=True)
        rep = hygiene.scan(tmp)
        self.assertGreaterEqual(len(rep["yellow"]), 1)
        text = hygiene.format_scan(rep)  # 不得抛 KeyError
        self.assertIn("card/DEMO", text)


class TestPlanAndApply(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _mk_repo(Path(tempfile.mkdtemp(prefix="hyg-clean-")))
        self.green = self.tmp / "node_modules"
        self.green.mkdir()
        (self.green / "big").write_bytes(b"x" * 2048)
        self.red = self.tmp / ".workbuddy"
        self.red.mkdir()
        (self.red / "cards").write_text("truth", encoding="utf-8")
        self.cache = self.tmp / "src" / "__pycache__"
        self.cache.mkdir(parents=True)
        (self.cache / "a.pyc").write_bytes(b"b" * 512)

    def test_plan_rejects_red_and_unknown(self) -> None:
        plan = hygiene.plan_clean(self.tmp, [
            str(self.green), str(self.red), str(self.cache),
            str(self.tmp / "seed.txt"), str(self.tmp / "elsewhere"),
        ])
        self.assertTrue(plan["ok"])
        self.assertEqual(len(plan["moves"]), 2)
        rejected = {r["path"]: r["why"] for r in plan["rejected"]}
        self.assertIn(str(self.red), rejected)
        self.assertIn("red", rejected[str(self.red)])

    def test_dry_run_no_side_effect(self) -> None:
        plan = hygiene.plan_clean(self.tmp, [str(self.green)])
        res = hygiene.apply_clean(plan, apply=False)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["applied"])
        self.assertTrue(self.green.exists())

    def test_apply_moves_without_deleting(self) -> None:
        plan = hygiene.plan_clean(self.tmp, [str(self.green), str(self.cache)])
        res = hygiene.apply_clean(plan, apply=True)
        self.assertEqual(len(res["moved"]), 2)
        self.assertFalse(self.green.exists())
        self.assertFalse(self.cache.exists())
        # 红区与源码完好
        self.assertTrue(self.red.exists())
        self.assertTrue((self.red / "cards").exists())
        self.assertTrue((self.tmp / "seed.txt").exists())
        # 文件被移进隔离区而非删除
        for m in res["moved"]:
            self.assertTrue(Path(m["to"]).exists(), m["to"])

    def test_apply_is_idempotent(self) -> None:
        plan = hygiene.plan_clean(self.tmp, [str(self.green)])
        hygiene.apply_clean(plan, apply=True)
        again = hygiene.apply_clean(plan, apply=True)
        self.assertEqual(len(again["moved"]), 0)
        self.assertTrue(all("幂等" in f["why"] for f in again["failed"]))


if __name__ == "__main__":
    unittest.main()

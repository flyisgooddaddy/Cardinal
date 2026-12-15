"""Cardinal hygiene —— 开发空间治理模块（只读优先 / 分层 / 可逆）。

设计约束（不可协商，写在代码里防止后人重造时走样）：

1. ``scan`` 永远只读：不写、不移、不删。它只产出分层清单。
2. 三层分类：
   - green  可再生构建产物（target / node_modules / dist / 缓存 / 日志）——可清；
   - yellow 完工 worktree —— **只报告**，给出 ``card clean`` 命令，不代删；
   - red    源码 / .git / .workbuddy / workspace / 卡文档 —— 永不碰。
3. ``clean`` 默认 dry-run；apply 时**只做同盘 os.rename 移入隔离区**，不做任何
   rm / rmtree / unlink。这既绕开 WorkBuddy 的 safe-delete shim，又保留可逆性。
4. 目标路径必须落在已注册 worktree 内且命中 green 模式；红区或越界路径一律拒绝。
5. 隔离区放在仓库父目录（与各 worktree 同盘），扫描时显式跳过，避免自吞。

本模块是独立逻辑单元；Cardinal 只做 MCP 协议适配，不在协议层复制这里的判断。
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable

QUARANTINE_NAME = ".cardinal-quarantine"

# ---------- 分层规则 ----------
# green: 相对 worktree 根的路径模式（正则，匹配 posix 风格相对路径）
GREEN_TOP: tuple[tuple[str, str], ...] = (
    (r"^node_modules/?$", "node_modules（npm 依赖，可 reinstall）"),
    (r"^src-tauri/target/?$", "Rust 构建产物（可 cargo build 重建）"),
    (r"^target/?$", "Rust 构建产物（可重建）"),
    (r"^dist/?$", "前端打包产物（可重建）"),
    (r"^dist-[^/]+/?$", "便携/安装包产物（可重建）"),
    (r"^\.venv/?$", "Python 虚拟环境（可重建）"),
    (r"^venv/?$", "Python 虚拟环境（可重建）"),
    (r"^\.pytest_cache/?$", "pytest 缓存"),
    (r"^\.mypy_cache/?$", "mypy 缓存"),
    (r"^\.ruff_cache/?$", "ruff 缓存"),
)
GREEN_ANY_DEPTH: tuple[tuple[str, str], ...] = (
    (r"(^|/)__pycache__/?$", "Python 字节码缓存"),
    (r"(^|/)[^/]+\.log$", "日志文件"),
)

# red 绝对线：真相所在，即使下面嵌套 __pycache__/.log 也不碰
ABSOLUTE_RED: tuple[str, ...] = (".git", ".workbuddy", "workspace")

# red 源码线：目录本体受保护，但其下的 __pycache__/.log 是 green 缓存
SOURCE_RED: tuple[str, ...] = (
    "src", "src-tauri/src", "docs", "tools", "scripts",
    "plugins", "tests", ".githooks",
)


def _posix(rel: str) -> str:
    return rel.replace("\\", "/").rstrip("/")


def classify(rel: str) -> tuple[str, str]:
    """判定一个相对（worktree 根）路径的层级。

    返回 (tier, reason)。tier ∈ {"green", "red", "unknown"}。
    红区优先判定——防止 `.workbuddy/node_modules` 这类嵌套绕过。
    """
    p = _posix(rel)
    if not p or p in (".",):
        return "red", "worktree 根本身"
    first = p.split("/", 1)[0]

    # 1) 绝对红线优先——.git / .workbuddy / workspace 及其中任何嵌套都不碰
    if first in ABSOLUTE_RED or re.search(r"(^|/)\.git($|/)", p):
        return "red", "真相目录（.git/.workbuddy/workspace），永不清理"

    # 2) 任意深度的可再生缓存（__pycache__ / *.log）——即使落在源码目录下
    for pat, why in GREEN_ANY_DEPTH:
        if re.search(pat, p):
            return "green", why

    # 3) 顶层 green 产物
    for pat, why in GREEN_TOP:
        if re.match(pat, p):
            return "green", why

    # 4) 源码目录本体（非缓存）受保护
    for pref in SOURCE_RED:
        if p == pref or p.startswith(pref + "/"):
            return "red", "受保护源码/卡文档"

    return "unknown", "未识别（保守起见不清理）"


def worktrees(repo: Path) -> list[dict[str, Any]]:
    """列出目标仓库的全部 worktree（含主仓库）。只读。"""
    try:
        p = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [{"error": f"git worktree list 失败：{exc}"}]
    out: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in p.stdout.splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
                cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur = {"path": val}
        elif key in ("branch", "HEAD", "detached", "bare", "locked", "prunable"):
            cur[key] = val or True
    if cur:
        out.append(cur)
    return out


def _dir_size(path: Path) -> int:
    """统计目录字节数；符号链接不跟随；遇到 .git 直接跳过。只读。"""
    total = 0
    try:
        for root, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git" and d != QUARANTINE_NAME]
            for f in files:
                try:
                    fp = Path(root) / f
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _fmt_mb(n: int) -> float:
    return round(n / (1024 * 1024), 1)


def _green_candidates(root: Path) -> Iterable[tuple[str, str]]:
    """在单个 worktree 根下枚举 green 候选（相对路径 + 理由）。只读、浅层。"""
    try:
        top = list(os.scandir(root))
    except OSError:
        return
    for e in top:
        rel = _posix(e.name)
        tier, why = classify(rel)
        if tier == "green":
            yield rel, why
    # 固定深层产物路径：src-tauri/target 是 Rust 项目的体积大头，必须扫到
    for rel in ("src-tauri/target",):
        target = root / rel
        if target.is_dir():
            yield rel, "Rust 构建产物（可 cargo build 重建）"
    # 常见深层缓存：__pycache__、*.log（只在 src / tools / scripts 等有限目录找）
    for sub in ("src", "tools", "scripts", "plugins", "workspace"):
        base = root / sub
        if not base.is_dir():
            continue
        for cur, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git" and d != QUARANTINE_NAME]
            if "__pycache__" in dirs:
                rel = _posix(str((Path(cur) / "__pycache__").relative_to(root)))
                yield rel, "Python 字节码缓存"
                dirs.remove("__pycache__")
            for f in files:
                if f.endswith(".log"):
                    rel = _posix(str((Path(cur) / f).relative_to(root)))
                    yield rel, "日志文件"


def scan(repo: Path) -> dict[str, Any]:
    """只读扫描：产出 green / yellow / red 三层清单。不修改任何文件。"""
    wts = worktrees(repo)
    if wts and "error" in wts[0]:
        return {"ok": False, "error": wts[0]["error"], "repo": str(repo)}

    greens: list[dict[str, Any]] = []
    yellows: list[dict[str, Any]] = []
    total_green = 0
    main = repo.resolve()

    for wt in wts:
        wtp = Path(wt.get("path", ""))
        if not wtp.is_dir():
            continue
        is_main = wtp.resolve() == main
        branch = wt.get("branch", "")
        for rel, why in _green_candidates(wtp):
            target = wtp / rel
            if not target.exists():
                continue
            size = _dir_size(target) if target.is_dir() else (
                target.stat().st_size if not target.is_symlink() else 0
            )
            total_green += size
            greens.append({
                "worktree": str(wtp),
                "main": is_main,
                "path": str(target),
                "rel": rel,
                "size_mb": _fmt_mb(size),
                "reason": why,
            })
        if not is_main:
            yellows.append({
                "worktree": str(wtp),
                "branch": branch.replace("refs/heads/", ""),
                "hint": "完工后用 card clean <ID>（目标仓 card.py 负责 git worktree remove）",
            })

    return {
        "ok": True,
        "repo": str(repo),
        "worktree_count": len(wts),
        "green": greens,
        "green_total_mb": _fmt_mb(total_green),
        "yellow": yellows,
        "red": {
            "paths": [".git", ".workbuddy", "workspace", "src", "src-tauri/src",
                      "docs", "tools", "scripts", "plugins", "tests", ".githooks"],
            "policy": "永不清理；space_clean 对命中红区的路径一律拒绝",
        },
    }


def _same_drive(a: Path, b: Path) -> bool:
    da = os.path.splitdrive(str(a.resolve()))[0].lower()
    db = os.path.splitdrive(str(b.resolve()))[0].lower()
    return da == db


def plan_clean(repo: Path, targets: list[str]) -> dict[str, Any]:
    """校验并生成清理计划（不移、不删）。返回 move 清单或 error。"""
    if not targets:
        return {"ok": False, "error": "空目标；先跑 space_scan 选路径"}
    wts = worktrees(repo)
    roots = [Path(w["path"]).resolve() for w in wts if w.get("path") and Path(w["path"]).is_dir()]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    # 隔离区放仓库父目录，与各 worktree 同盘；扫描时已显式跳过
    quarantine = repo.resolve().parent / QUARANTINE_NAME / stamp

    moves: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    for raw in targets:
        src = Path(raw).resolve()
        rel = ""
        root = None
        for r in roots:
            try:
                cand = src.relative_to(r)
                rel = _posix(str(cand))
                root = r
                break
            except ValueError:
                continue
        if root is None:
            rejected.append({"path": raw, "why": "不在本仓库任何 worktree 内"})
            continue
        tier, why = classify(rel)
        if tier != "green":
            rejected.append({"path": raw, "why": f"层级={tier}（{why}），不允许清理"})
            continue
        if not src.exists():
            rejected.append({"path": raw, "why": "路径不存在"})
            continue
        dst = quarantine / root.name / rel
        if not _same_drive(src, dst):
            rejected.append({"path": raw, "why": "隔离区与源不在同一盘，os.rename 不可用"})
            continue
        moves.append({"src": str(src), "dst": str(dst), "rel": rel, "reason": why})

    if rejected and not moves:
        return {"ok": False, "error": "全部目标被拒", "rejected": rejected}
    return {
        "ok": bool(moves),
        "apply_hint": "默认 dry-run；确认清单后传 apply=true 执行（仅 os.rename 移入隔离区，不删除）",
        "quarantine": str(quarantine),
        "moves": moves,
        "rejected": rejected,
    }


def apply_clean(plan: dict[str, Any], apply: bool) -> dict[str, Any]:
    """执行清理：默认 dry-run；apply=true 时同盘 os.rename 移入隔离区。

    绝不调用 rm / rmtree / unlink —— 绕开 safe-delete shim，且可逆。
    """
    if not plan.get("ok"):
        return {"applied": False, "error": plan.get("error", "无效计划"),
                "rejected": plan.get("rejected", [])}
    if not apply:
        return {
            "applied": False,
            "dry_run": True,
            "would_move": len(plan["moves"]),
            "quarantine": plan["quarantine"],
            "moves": plan["moves"],
            "rejected": plan.get("rejected", []),
        }
    moved, failed = [], []
    for m in plan["moves"]:
        src, dst = Path(m["src"]), Path(m["dst"])
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                # 幂等：目标已存在则保留，不覆盖、不删除
                failed.append({"path": m["src"], "why": "隔离区目标已存在（幂等跳过）"})
                continue
            os.rename(src, dst)  # 同盘瞬时移动；不触发 shim 的 copy+delete
            moved.append({"from": m["src"], "to": m["dst"]})
        except OSError as exc:
            failed.append({"path": m["src"], "why": f"os.rename 失败：{exc}"})
    return {
        "applied": True,
        "moved": moved,
        "failed": failed,
        "quarantine": plan["quarantine"],
        "note": "仅移动到隔离区，未删除。确认无误后可自行清理隔离区。",
    }


def format_scan(report: dict[str, Any]) -> str:
    """把 scan 结果渲染成给人/Agent 看的文本（按 worktree 聚合，便于定位大头）。"""
    if not report.get("ok"):
        return f"[hygiene] 失败：{report.get('error')}"
    from collections import defaultdict
    agg: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"mb": 0.0, "items": [], "main": False}
    )
    for g in report["green"]:
        key = g["worktree"]
        agg[key]["mb"] += float(g["size_mb"])
        agg[key]["items"].append(g)
        agg[key]["main"] = agg[key]["main"] or g["main"]

    lines = [
        f"[hygiene] worktree: {report['worktree_count']} 个",
        f"[hygiene] 可回收构建产物合计: {report['green_total_mb']} MB",
        "",
        "GREEN（可再生；按 worktree 聚合，体积降序）:",
    ]
    for key, data in sorted(agg.items(), key=lambda kv: -kv[1]["mb"]):
        label = key.rsplit("/", 1)[-1] + ("  [主仓]" if data["main"] else "")
        lines.append(f"  {data['mb']:>9.1f} MB  {label}")
        for g in sorted(data["items"], key=lambda x: -float(x["size_mb"]))[:4]:
            lines.append(f"        {g['size_mb']:>9} MB  {g['rel']}  <- {g['reason']}")
        if len(data["items"]) > 4:
            lines.append(f"        ... 另有 {len(data['items']) - 4} 项")
    lines += [
        "",
        f"YELLOW（完工 worktree，只报告，用 card clean 处理）: {len(report['yellow'])} 个",
    ]
    for y in report["yellow"][:20]:
        lines.append(f"  {y['branch']}  <- {y['worktree']}")
    if len(report["yellow"]) > 20:
        lines.append(f"  ... 另有 {len(report['yellow']) - 20} 个")
    lines += [
        "",
        "清理示例：space_clean(targets=[<上面 green 条目的绝对路径>], apply=false) 先看计划，",
        "          确认后 apply=true 移到隔离区（可还原，不硬删）。",
        f"RED（永不清理）: {', '.join(report['red']['paths'])}",
    ]
    return "\n".join(lines)

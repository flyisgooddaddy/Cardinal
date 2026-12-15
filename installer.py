#!/usr/bin/env python3
"""cardinal-install —— 把 Cardinal 装进 Codex / OpenCode / WorkBuddy 的 MCP 配置。

安装器只做一件事：在目标 Agent 的配置里写一个名为 ``cardinal`` 的 MCP server
条目，指向本仓库的 cardinal.py。它不碰 claim、不碰任何目标项目仓库。

格式（2026-12 核实，来自各 Agent 官方文档与本机真实配置）：
  - Codex     ~/.codex/config.toml      TOML  [mcp_servers.cardinal]   command 字符串
  - WorkBuddy ~/.workbuddy/mcp.json     JSON  mcpServers.cardinal      command + args + env
  - OpenCode  ~/.config/opencode/opencode.json (或 ~/.opencode/opencode.json)
                                        JSON  mcp.servers.cardinal     type=local, command 数组

安全约束：
  1. 只增不覆盖已有同名条目；要改先 uninstall 再 install（或 --force）。
  2. 默认 dry-run —— 必须显式 --apply 才写盘。
  3. 备份原配置到 <config>.cardinal.bak（仅在真写、且文件已存在时）。
  4. 所有路径探测基于传参 home，测试时给临时目录，不碰用户真实配置。

用法::
    python installer.py --agent codex --repo /path/to/project --apply
    python installer.py --agent all --apply           # 装进所有探测到的 Agent
    python installer.py --agent codex --uninstall --apply
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

SERVER_NAME = "cardinal"


# ── Python 解释器探测 ────────────────────────────────────────────────
def detect_python() -> str:
    """返回当前 Python 解释器的可执行路径。

    优先用 sys.executable —— 安装器被哪个 python 跑起来，就以哪个为准，
    避免 Windows 上 python / python3 / py 的歧义。找不到才回退 PATH 探测。
    """
    exe = sys.executable
    if exe and Path(exe).is_file():
        return str(Path(exe).resolve())
    for name in ("python3", "python", "py"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("找不到 Python 解释器；请用绝对路径运行安装器")


def cardinal_script() -> Path:
    """Cardinal 主程序路径（安装器与它同目录）。"""
    return Path(__file__).resolve().parent / "cardinal.py"


# ── 各 Agent 配置定位 ───────────────────────────────────────────────
def _home() -> Path:
    return Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())


def config_paths(home: Path | None = None) -> dict[str, Path]:
    """每个 Agent 的全局配置文件路径（存在与否由调用方判断）。"""
    h = (home or _home()).expanduser()
    return {
        "codex": h / ".codex" / "config.toml",
        "workbuddy": h / ".workbuddy" / "mcp.json",
        # OpenCode 两个约定位置都探测，优先 V2 常用的 ~/.config/opencode
        "opencode": h / ".config" / "opencode" / "opencode.json",
    }


def _opencode_fallback(home: Path) -> Path:
    return home / ".opencode" / "opencode.json"


def detect_agents(home: Path | None = None) -> dict[str, Path]:
    """返回本机实际存在配置的 Agent（codex/workbuddy/opencode）。"""
    h = (home or _home()).expanduser()
    paths = config_paths(h)
    found: dict[str, Path] = {}
    if paths["codex"].is_file():
        found["codex"] = paths["codex"]
    if paths["workbuddy"].is_file():
        found["workbuddy"] = paths["workbuddy"]
    for p in (paths["opencode"], _opencode_fallback(h)):
        if p.is_file():
            found["opencode"] = p
            break
    return found


# ── 条目构造 ────────────────────────────────────────────────────────
def _entry(repo: str | None) -> dict[str, Any]:
    """构造 JSON 形态的条目（WorkBuddy / OpenCode 共用）。"""
    python = detect_python()
    script = str(cardinal_script())
    env = {}
    if repo:
        env["CARDINAL_REPO"] = str(Path(repo).expanduser().resolve())
    return {"command": python, "args": [script], "env": env}


def _toml_literal(value: str) -> str:
    """TOML 单引号字面串：路径里的反斜杠原样保留，不需转义。"""
    return "'" + value.replace("'", "''") + "'"


def _codex_block(repo: str | None) -> str:
    """Codex 的 [mcp_servers.cardinal] TOML 段。"""
    python = detect_python()
    script = str(cardinal_script())
    lines = [
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {_toml_literal(python)}",
        f"args = [{_toml_literal(script)}]",
    ]
    if repo:
        lines.append(f"env = {{ CARDINAL_REPO = {_toml_literal(str(Path(repo).expanduser().resolve()))} }}")
    return "\n".join(lines) + "\n"


def _opencode_entry(repo: str | None) -> dict[str, Any]:
    """OpenCode 的 local server 条目：command 是数组，环境变量叫 environment。"""
    base = _entry(repo)
    return {
        "type": "local",
        "command": [base["command"], *base["args"]],
        "environment": base["env"],
    }


# ── 写盘（备份 + 原子替换）─────────────────────────────────────────
def _write_atomic(path: Path, text: str, backup: bool) -> str | None:
    """写配置：先备份原文件，再临时文件 + 原子替换。返回备份路径或 None。"""
    backup_path = None
    if backup and path.is_file():
        backup_path = path.with_name(path.name + ".cardinal.bak")
        shutil.copy2(path, backup_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".cardinal.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    return str(backup_path) if backup_path else None


# ── 各格式的安装 / 卸载 ────────────────────────────────────────────
def _install_json(path: Path, repo: str | None, apply: bool, force: bool,
                  opencode: bool = False) -> dict[str, Any]:
    # 备份看"文件在不在"，不是"条目在不在"：首次安装改的也是用户的现有配置。
    file_existed = path.is_file()
    data: dict[str, Any] = {}
    if file_existed:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {}
    if opencode:
        container = data.setdefault("mcp", {}).setdefault("servers", {})
        entry = _opencode_entry(repo)
    else:
        container = data.setdefault("mcpServers", {})
        entry = _entry(repo)

    existed = SERVER_NAME in container
    if existed and not force:
        return {"agent": "opencode" if opencode else "workbuddy", "path": str(path),
                "status": "skip", "reason": "entry already exists; use --force or uninstall first"}
    container[SERVER_NAME] = entry
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if not apply:
        return {"agent": "opencode" if opencode else "workbuddy", "path": str(path),
                "status": "dry-run", "would_write": text}
    backup = _write_atomic(path, text, backup=file_existed)
    return {"agent": "opencode" if opencode else "workbuddy", "path": str(path),
            "status": "installed" if not existed else "updated", "backup": backup}


def _install_codex(path: Path, repo: str | None, apply: bool, force: bool) -> dict[str, Any]:
    file_existed = path.is_file()
    text = path.read_text(encoding="utf-8") if file_existed else ""
    marker = f"[mcp_servers.{SERVER_NAME}]"
    existed = marker in text
    if existed and not force:
        return {"agent": "codex", "path": str(path), "status": "skip",
                "reason": "section already exists; use --force or uninstall first"}
    if existed:
        # 替换旧段（从 marker 到下一个 [ 段或文件末尾）
        start = text.index(marker)
        next_section = text.find("\n[", start + len(marker))
        end = next_section + 1 if next_section != -1 else len(text)
        text = text[:start] + text[end:]
    block = _codex_block(repo)
    new_text = text.rstrip("\n") + "\n\n" + block if text.strip() else block
    if not apply:
        return {"agent": "codex", "path": str(path), "status": "dry-run", "would_write": new_text}
    backup = _write_atomic(path, new_text, backup=file_existed)
    return {"agent": "codex", "path": str(path),
            "status": "updated" if existed else "installed", "backup": backup}


def _uninstall_codex(path: Path, apply: bool) -> dict[str, Any]:
    if not path.is_file():
        return {"agent": "codex", "path": str(path), "status": "absent"}
    text = path.read_text(encoding="utf-8")
    marker = f"[mcp_servers.{SERVER_NAME}]"
    if marker not in text:
        return {"agent": "codex", "path": str(path), "status": "absent"}
    start = text.index(marker)
    next_section = text.find("\n[", start + len(marker))
    end = next_section + 1 if next_section != -1 else len(text)
    new_text = text[:start] + text[end:]
    if not apply:
        return {"agent": "codex", "path": str(path), "status": "dry-run", "would_write": new_text}
    backup = _write_atomic(path, new_text, backup=True)
    return {"agent": "codex", "path": str(path), "status": "removed", "backup": backup}


def _uninstall_json(path: Path, apply: bool, opencode: bool = False) -> dict[str, Any]:
    agent = "opencode" if opencode else "workbuddy"
    if not path.is_file():
        return {"agent": agent, "path": str(path), "status": "absent"}
    data: dict[str, Any] = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"agent": agent, "path": str(path), "status": "absent"}
    container = (data.get("mcp", {}).get("servers") if opencode
                 else data.get("mcpServers"))
    if not isinstance(container, dict) or SERVER_NAME not in container:
        return {"agent": agent, "path": str(path), "status": "absent"}
    del container[SERVER_NAME]
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if not apply:
        return {"agent": agent, "path": str(path), "status": "dry-run", "would_write": text}
    backup = _write_atomic(path, text, backup=True)
    return {"agent": agent, "path": str(path), "status": "removed", "backup": backup}


def install(agent: str, repo: str | None, apply: bool, force: bool,
            home: Path | None = None) -> dict[str, Any]:
    h = (home or _home()).expanduser()
    paths = config_paths(h)
    if agent == "codex":
        return _install_codex(paths["codex"], repo, apply, force)
    if agent == "workbuddy":
        return _install_json(paths["workbuddy"], repo, apply, force)
    if agent == "opencode":
        p = paths["opencode"] if paths["opencode"].is_file() else _opencode_fallback(h)
        return _install_json(p, repo, apply, force, opencode=True)
    raise ValueError(f"unknown agent: {agent}")


def uninstall(agent: str, apply: bool, home: Path | None = None) -> dict[str, Any]:
    h = (home or _home()).expanduser()
    paths = config_paths(h)
    if agent == "codex":
        return _uninstall_codex(paths["codex"], apply)
    if agent == "workbuddy":
        return _uninstall_json(paths["workbuddy"], apply)
    if agent == "opencode":
        p = paths["opencode"] if paths["opencode"].is_file() else _opencode_fallback(h)
        return _uninstall_json(p, apply, opencode=True)
    raise ValueError(f"unknown agent: {agent}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Install Cardinal into an agent's MCP config")
    ap.add_argument("--agent", default="all",
                    help="codex / workbuddy / opencode / all（默认 all，只装到已探测到的）")
    ap.add_argument("--repo", default=None,
                    help="目标项目路径，写入 CARDINAL_REPO（默认不写，运行时用 --repo 或 env 传）")
    ap.add_argument("--apply", action="store_true", help="真写盘；默认是 dry-run")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 cardinal 条目")
    ap.add_argument("--uninstall", action="store_true", help="卸载而非安装")
    args = ap.parse_args()

    home = _home()
    targets = detect_agents(home)
    if args.agent == "all":
        agents = list(targets)
        if not agents:
            print("[installer] 未探测到任何已配置的 Agent；用 --agent 指定具体名字", file=sys.stderr)
            return 1
    else:
        agents = [args.agent]
        if args.agent in ("opencode",) and args.agent not in targets:
            targets[args.agent] = config_paths(home)["opencode"]

    for agent in agents:
        result = uninstall(agent, args.apply, home) if args.uninstall \
            else install(agent, args.repo, args.apply, args.force, home)
        print(f"[{agent}] {result['status']}: {result['path']}")
        if result.get("backup"):
            print(f"  backup: {result['backup']}")
        if result.get("reason"):
            print(f"  reason: {result['reason']}")
        if result.get("status") == "dry-run":
            print("  --- would write ---")
            print(result["would_write"], end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

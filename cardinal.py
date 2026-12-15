#!/usr/bin/env python3
"""Cardinal —— 把 card 施工工作流暴露成 MCP server（stdio / JSON-RPC）。

设计约束（不可违反）：
  1. 本文件不含任何 claim/start/finish 的业务逻辑。唯一实现是目标仓库的
     ``tools/dev/card.py``；Cardinal 只做 MCP 协议 <-> CLI 参数的适配。
  2. claim 状态的唯一真相是目标仓库的 ``refs/cards/<ID>/claim``（git ref）。
     Cardinal 不缓存、不复制、不改写它。
  3. stdout 是 JSON-RPC 协议通道；任何诊断信息只能写 stderr。
  4. 危险动作（start/finish/clean）默认 dry-run，显式 ``yes: true`` 才真跑。

用法::

    python cardinal.py --repo /path/to/Boot_Runtime1.0

环境变量 ``CARDINAL_REPO`` 可替代 ``--repo``；单次工具调用也可用 ``repo``
字段覆盖，便于一个 server 服务多个采用 card 工作流的仓库。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import hygiene

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_NAME = "cardinal"
#: 版本号单一真相是 pyproject.toml 的 [project].version。
#: 源码单文件分发（没带 pyproject.toml）时退回 FALLBACK_VERSION，保证能握手。
FALLBACK_VERSION = "0.4.0"
_PYPROJECT = Path(__file__).resolve().parent / "pyproject.toml"
DEFAULT_TIMEOUT = 300  # npm run ci 可能跑几分钟
#: 内置骨架模板目录（card init 从这里读取，改骨架只改这里）。
SCAFFOLD = Path(__file__).resolve().parent / "scaffold"


def _read_version() -> str:
    """从 pyproject.toml 读版本（标准库 tomllib 或正则，零第三方依赖）。"""
    if not _PYPROJECT.is_file():
        return FALLBACK_VERSION
    try:
        text = _PYPROJECT.read_text(encoding="utf-8")
    except OSError:
        return FALLBACK_VERSION
    try:  # Python 3.11+
        import tomllib
        return str(tomllib.loads(text)["project"]["version"])
    except (ImportError, KeyError, ValueError):
        import re
        m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
        return m.group(1) if m else FALLBACK_VERSION


SERVER_VERSION = _read_version()


def log(msg: str) -> None:
    """诊断信息只走 stderr —— stdout 是协议通道，污染即断连。"""
    print(f"[cardinal] {msg}", file=sys.stderr, flush=True)


# ── 工具定义（单一来源：既生成 inputSchema，也驱动参数映射） ─────────────
#
# 每个 param 的 mode：
#   pos   -> 位置参数，值直接追加
#   flag  -> 布尔开关，true 时追加 flag 名
#   opt   -> 带值选项，追加 [flag, value]
# 通用字段：name / type / mode / flag / required / default / description
SPECS: list[dict[str, Any]] = [
    {
        "name": "card_list",
        "description": (
            "列出目标仓库所有施工卡及其派生状态（claim / 卡文档 / worktree）。"
            "只读，不修改任何状态。对应 `card.py list`。"
        ),
        "cli": "list",
        "params": [],
    },
    {
        "name": "card_status",
        "description": "查看单张卡的完整状态。只读。对应 `card.py status <id>`。",
        "cli": "status",
        "params": [{"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID，如 D1-CARD-CLAIM"}],
    },
    {
        "name": "card_register",
        "description": (
            "原子注册一张新卡（CAS：create-if-absent，写 refs/cards/<ID>/created）。"
            "只占坑，不写卡配置——配置和文档仍需 agent 自行创建并提交。"
        ),
        "cli": "register",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "新卡 ID"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "required": True, "description": "注册人 agent id"},
        ],
    },
    {
        "name": "card_claim",
        "description": (
            "认领或续租一张卡。CAS 原子操作：未认领时创建 ref，本人续租，"
            "过期可抢占。租约只是协作约定，不是安全边界。对应 `card.py claim`。"
        ),
        "cli": "claim",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "required": True, "description": "认领人 agent id"},
            {"name": "minutes", "type": "integer", "mode": "opt", "flag": "--minutes", "default": 60, "description": "租约分钟数，默认 60"},
        ],
    },
    {
        "name": "card_release",
        "description": "释放自己认领的卡（删 claim ref）。护栏可能拦下未提交改动等情形。对应 `card.py release`。",
        "cli": "release",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "required": True, "description": "释放人 agent id"},
            {"name": "force", "type": "boolean", "mode": "flag", "flag": "--force", "default": False, "description": "越过护栏（会留痕打印越过了什么）"},
        ],
    },
    {
        "name": "card_start",
        "description": (
            "建 worktree + 分支并开工。**默认 dry-run**：只打印将执行的命令，"
            "必须 yes=true 才真跑。真跑前目标仓库需自行备份 .git。"
        ),
        "cli": "start",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "base", "type": "string", "mode": "opt", "flag": "--base", "default": "master", "description": "起分支的基点，默认 master"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "description": "自己的 agent id（自己的活租约不算拦下理由）"},
            {"name": "yes", "type": "boolean", "mode": "flag", "flag": "--yes", "default": False, "description": "true 才真建 worktree"},
            {"name": "force", "type": "boolean", "mode": "flag", "flag": "--force", "default": False, "description": "越过活 claim 护栏"},
        ],
    },
    {
        "name": "card_check",
        "description": (
            "在卡的 worktree 里跑契约与门禁检查（owns / plugin_lint / boundary / "
            "plugin_conformance / npm run ci）。**默认 dry-run**，yes=true 才真跑。"
        ),
        "cli": "check",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "strict_owns", "type": "boolean", "mode": "flag", "flag": "--strict-owns", "default": False, "description": "owns 越界时失败而非仅警告"},
            {"name": "yes", "type": "boolean", "mode": "flag", "flag": "--yes", "default": False, "description": "true 才真执行检查"},
        ],
    },
    {
        "name": "card_finish",
        "description": (
            "提交卡内**已暂存**的改动并回填状态。脚本不替你 git add -A。"
            "**默认 dry-run**，yes=true 才真提交。"
        ),
        "cli": "finish",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "message", "type": "string", "mode": "opt", "flag": "--message", "required": True, "description": "提交信息"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "description": "自己的 agent id"},
            {"name": "yes", "type": "boolean", "mode": "flag", "flag": "--yes", "default": False, "description": "true 才真提交"},
            {"name": "force", "type": "boolean", "mode": "flag", "flag": "--force", "default": False, "description": "越过护栏（会留痕打印越过了什么）"},
        ],
    },
    {
        "name": "card_clean",
        "description": (
            "清理完工卡的 worktree 与分支。**默认 dry-run**，yes=true 才真删。"
            "注意：真删会触发本机 safe-delete shim，目标仓库需自备防护。"
        ),
        "cli": "clean",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "yes", "type": "boolean", "mode": "flag", "flag": "--yes", "default": False, "description": "true 才真清理"},
            {"name": "force", "type": "boolean", "mode": "flag", "flag": "--force", "default": False, "description": "越过护栏"},
            {"name": "agent", "type": "string", "mode": "opt", "flag": "--agent", "description": "自己的 agent id"},
        ],
    },
    {
        "name": "card_void",
        "description": "作废一张卡（契约错了/不做了）—— 标记状态而非删文件。对应 `card.py void`。",
        "cli": "void",
        "params": [
            {"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"},
            {"name": "reason", "type": "string", "mode": "opt", "flag": "--reason", "required": True, "description": "作废理由"},
            {"name": "superseded_by", "type": "string", "mode": "opt", "flag": "--superseded-by", "description": "替代它的卡 ID"},
        ],
    },
    {
        "name": "card_dependents",
        "description": "列出依赖某张卡的卡（契约变更失效传播）。只读。对应 `card.py dependents`。",
        "cli": "dependents",
        "params": [{"name": "id", "type": "string", "mode": "pos", "required": True, "description": "卡 ID"}],
    },
]


def _schema_for(spec: dict[str, Any]) -> dict[str, Any]:
    """由 SPECS 生成 MCP tool 定义；每个工具额外注入可选 repo 覆盖。"""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for p in spec["params"]:
        prop: dict[str, Any] = {"type": p["type"], "description": p["description"]}
        if p.get("default") is not None:
            prop["default"] = p["default"]
        properties[p["name"]] = prop
        if p.get("required"):
            required.append(p["name"])
    properties["repo"] = {
        "type": "string",
        "description": "可选：覆盖本工具调用的目标仓库路径（默认用 server 启动时的 --repo）。",
    }
    return {
        "name": spec["name"],
        "description": spec["description"],
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


TOOLS: list[dict[str, Any]] = [_schema_for(s) for s in SPECS]
# card_repo_info 不调 CLI，单独定义
TOOLS.append(
    {
        "name": "card_repo_info",
        "description": (
            "只读探针：报告目标仓库路径、当前分支、card.py 是否存在、"
            "以及所有 refs/cards/* claim 租约。连上后先调它确认目标正确。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "可选：覆盖目标仓库路径。"}
            },
            "required": [],
            "additionalProperties": False,
        },
    }
)
TOOLS.append(
    {
        "name": "card_init",
        "description": (
            "把一个通用的 card 工作流骨架装进目标仓库（card.py + 卡模板 + "
            "卡文档模板 + .gitignore 片段），此后所有 card_* 工具即可对该仓库使用。"
            "只增不覆盖：已存在的文件跳过并报告，可安全重复运行。目标须是 git 仓库。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "可选：覆盖目标仓库路径。"},
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "true 只报告将写入哪些文件，不实际落盘。",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    }
)
TOOLS.append(
    {
        "name": "space_scan",
        "description": (
            "只读扫描目标仓库及其全部 worktree 的开发空间占用，分三层报告："
            "GREEN=可再生构建产物(target/node_modules/dist/缓存/日志，可清)；"
            "YELLOW=完工 worktree(只报告，用 card clean 处理)；"
            "RED=.git/.workbuddy/workspace/源码/卡文档(永不碰)。"
            "本工具绝不写、移、删任何文件。先跑它拿到确切路径再决定清理。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "可选：覆盖目标仓库路径。"}
            },
            "required": [],
            "additionalProperties": False,
        },
    }
)
TOOLS.append(
    {
        "name": "space_clean",
        "description": (
            "清理开发空间：把 GREEN 构建产物同盘 os.rename 移入隔离区(可还原)，"
            "绝不 rm/rmtree，绝不碰 RED 区。默认 dry-run 只出计划，"
            "必须先 space_scan 拿到 targets 路径；apply=true 才真移动。"
            "YELLOW worktree 不在此处理，请用 card clean。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "可选：覆盖目标仓库路径。"},
                "targets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要清理的绝对路径清单（来自 space_scan 的 green[].path）。",
                },
                "apply": {
                    "type": "boolean",
                    "default": False,
                    "description": "true 才真移动到隔离区；false 只出 dry-run 计划。",
                },
            },
            "required": ["targets"],
            "additionalProperties": False,
        },
    }
)
SPEC_BY_NAME = {s["name"]: s for s in SPECS}


def _repo_for(args: dict[str, Any], default_repo: Path) -> Path:
    raw = str(args.get("repo") or default_repo)
    return Path(raw).expanduser().resolve()


def _build_argv(spec: dict[str, Any], args: dict[str, Any], repo: Path) -> list[str]:
    """把 MCP 工具参数严格映射成 card.py 的 argv —— 不做任何逻辑判断。"""
    card_py = repo / "tools" / "dev" / "card.py"
    argv = [sys.executable, str(card_py), spec["cli"]]
    for p in spec["params"]:
        name = p["name"]
        if name not in args:
            continue
        value = args[name]
        mode = p["mode"]
        if mode == "pos":
            argv.append(str(value))
        elif mode == "flag":
            if value:
                argv.append(p["flag"])
        elif mode == "opt":
            if value is not None and value != "":
                argv += [p["flag"], str(value)]
    return argv


def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _run(argv: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return subprocess.run(
        argv, cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, env=env,
    )


def _tool_repo_info(repo: Path, timeout: int) -> dict[str, Any]:
    if not repo.is_dir():
        return _text_result(f"目标仓库不存在：{repo}", is_error=True)
    card_py = repo / "tools" / "dev" / "card.py"
    lines = [
        f"repo: {repo}",
        f"card.py: {'OK' if card_py.is_file() else 'MISSING'}",
    ]
    for label, argv in (
        ("branch", ["git", "-C", str(repo), "branch", "--show-current"]),
        ("head", ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"]),
    ):
        try:
            p = _run(argv, repo, timeout)
            lines.append(f"{label}: {p.stdout.strip() if p.returncode == 0 else '(unavailable)'}")
        except (OSError, subprocess.SubprocessError):
            lines.append(f"{label}: (unavailable)")
    try:
        p = _run(
            ["git", "-C", str(repo), "for-each-ref",
             "--format=%(refname:short) %(objectname:short)", "refs/cards/"],
            repo, timeout,
        )
        claims = [line for line in p.stdout.splitlines() if line.strip().endswith("/claim ")]
        lines.append("claims:")
        lines.extend(f"  {c}" for c in claims) if claims else lines.append("  (none)")
    except (OSError, subprocess.SubprocessError):
        lines.append("claims: (unavailable)")
    return _text_result("\n".join(lines), is_error=not card_py.is_file())


def _tool_init(repo: Path, dry_run: bool) -> dict[str, Any]:
    """把内置骨架复制进目标仓库，只增不覆盖。

    skeleton 的权威副本在 Cardinal 的 scaffold/ 目录；写出去的那份 card.py
    就是日后所有 card_* 工具调用的唯一实现——Cardinal 自己不实现 card 逻辑。
    """
    if not repo.is_dir():
        return _text_result(f"目标仓库不存在：{repo}", is_error=True)
    try:
        code = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-dir"],
            capture_output=True, timeout=10,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        code = 1
    if code != 0:
        return _text_result(f"目标目录不是 git 仓库：{repo}\ncard init 需要一个 git 仓库（claim 用 git ref 做 CAS）。", is_error=True)
    if not SCAFFOLD.is_dir():
        return _text_result(f"内置骨架缺失：{SCAFFOLD}（Cardinal 安装不完整）", is_error=True)

    # (scaffold 相对路径, 目标相对路径) —— .gitignore 单独按追加处理
    files = [
        ("tools/dev/card.py", "tools/dev/card.py"),
        ("tools/dev/cards/_TEMPLATE.yaml", "tools/dev/cards/_TEMPLATE.yaml"),
        ("docs/planning/_TEMPLATE.md", "docs/planning/_TEMPLATE.md"),
    ]
    written, skipped, errors = [], [], []
    for src_rel, dst_rel in files:
        src = SCAFFOLD / src_rel
        dst = repo / dst_rel
        if not src.is_file():
            errors.append(f"骨架文件缺失：{src_rel}")
            continue
        if dst.exists():
            skipped.append(f"{dst_rel}（已存在，未覆盖）")
            continue
        if dry_run:
            written.append(f"{dst_rel}（dry-run，将写入）")
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            written.append(dst_rel)
        except OSError as exc:
            errors.append(f"{dst_rel} 写入失败：{exc}")

    # .gitignore：以片段形式追加，且不重复追加
    gi = repo / ".gitignore"
    marker = "# ── Cardinal card workflow"
    gi_line = "（dry-run，将追加片段）" if dry_run else "（已追加片段）"
    snippet_path = SCAFFOLD / ".gitignore.append"
    snippet = snippet_path.read_text(encoding="utf-8") if snippet_path.is_file() else ""
    if not snippet:
        gi_note = ".gitignore: 骨架无片段，跳过"
    else:
        existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
        if marker in existing:
            gi_note = ".gitignore: 已含 Cardinal 片段，跳过"
        elif dry_run:
            gi_note = f".gitignore: {gi_line}"
        else:
            try:
                with gi.open("a", encoding="utf-8") as fh:
                    fh.write(snippet)
                gi_note = f".gitignore: {gi_line}"
            except OSError as exc:
                errors.append(f".gitignore 追加失败：{exc}")
                gi_note = ".gitignore: 追加失败"

    lines = [f"card init -> {repo}"]
    lines.append(f"写入 {len(written)}：")
    lines.extend(f"  + {w}" for w in written)
    lines.append(f"跳过 {len(skipped)}：")
    lines.extend(f"  = {s}" for s in skipped)
    lines.append(gi_note)
    if errors:
        lines.append("错误：")
        lines.extend(f"  ! {e}" for e in errors)
    else:
        lines.append("")
        lines.append("下一步：把 _TEMPLATE.yaml / _TEMPLATE.md 复制成你的卡号并填写，然后 card_register → card_claim → card_start。")
    return _text_result("\n".join(lines), is_error=bool(errors))


def _tool_space_scan(repo: Path) -> dict[str, Any]:
    report = hygiene.scan(repo)
    return _text_result(hygiene.format_scan(report), is_error=not report.get("ok", False))


def _tool_space_clean(repo: Path, args: dict[str, Any]) -> dict[str, Any]:
    targets = args.get("targets")
    if not isinstance(targets, list) or not targets:
        return _text_result("targets 必须是非空路径数组（来自 space_scan 的 green[].path）",
                            is_error=True)
    apply = bool(args.get("apply", False))
    plan = hygiene.plan_clean(repo, [str(t) for t in targets])
    if not plan.get("ok") and not plan.get("moves"):
        return _text_result(
            "清理计划无效：" + str(plan.get("error", "未知")) +
            "\n" + "\n".join(f"  ! {r['path']}: {r['why']}" for r in plan.get("rejected", [])),
            is_error=True,
        )
    result = hygiene.apply_clean(plan, apply)
    lines = [f"space_clean -> {repo}"]
    if not apply:
        lines.append(f"DRY-RUN：将移动 {result.get('would_move', 0)} 项到隔离区（未执行）")
        lines.append(f"  隔离区：{result.get('quarantine')}")
        lines.extend(f"  ~ {m['src']}" for m in result.get("moves", []))
    else:
        lines.append(f"已移动 {len(result.get('moved', []))} 项（os.rename，未删除）：")
        lines.extend(f"  + {m['from']}  ->  {m['to']}" for m in result.get("moved", []))
        if result.get("failed"):
            lines.append("未处理：")
            lines.extend(f"  ! {f['path']}: {f['why']}" for f in result["failed"])
        lines.append(f"隔离区：{result.get('quarantine')}")
        lines.append("确认无误后可自行清理隔离区；Cardinal 永不硬删。")
    rejected = plan.get("rejected", [])
    if rejected:
        lines.append("拒绝清单：")
        lines.extend(f"  x {r['path']}: {r['why']}" for r in rejected)
    return _text_result("\n".join(lines), is_error=False)


def call_tool(name: str, args: dict[str, Any], default_repo: Path, timeout: int) -> dict[str, Any]:
    repo = _repo_for(args, default_repo)
    if name == "card_repo_info":
        return _tool_repo_info(repo, timeout)
    if name == "card_init":
        return _tool_init(repo, bool(args.get("dry_run", False)))
    if name == "space_scan":
        return _tool_space_scan(repo)
    if name == "space_clean":
        return _tool_space_clean(repo, args)
    spec = SPEC_BY_NAME.get(name)
    if spec is None:
        return _text_result(f"未知工具：{name}", is_error=True)
    # 必填参数校验在 Cardinal 层拦截，避免把残缺 argv 丢给 argparse 产生含糊报错
    missing = [p["name"] for p in spec["params"] if p.get("required") and not args.get(p["name"])]
    if missing:
        return _text_result(f"缺少必填参数：{', '.join(missing)}", is_error=True)
    card_py = repo / "tools" / "dev" / "card.py"
    if not card_py.is_file():
        return _text_result(
            f"目标仓库没有 tools/dev/card.py：{repo}\n"
            "Cardinal 不自带 card 逻辑——它只包装目标仓库的唯一实现。",
            is_error=True,
        )
    argv = _build_argv(spec, args, repo)
    log(f"{name} -> {argv[1:]} (cwd={repo})")
    try:
        p = _run(argv, repo, timeout)
    except subprocess.TimeoutExpired:
        return _text_result(f"工具超时（{timeout}s）：{name}", is_error=True)
    except OSError as exc:
        return _text_result(f"启动 card.py 失败：{exc}", is_error=True)
    output = p.stdout + (("\n[stderr]\n" + p.stderr) if p.stderr.strip() else "")
    return _text_result(output.rstrip("\n") or f"(无输出，exit={p.returncode})", is_error=p.returncode != 0)


# ── MCP / JSON-RPC 协议层 ──────────────────────────────────────────────
def _ok(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def dispatch(msg: dict[str, Any], default_repo: Path, timeout: int) -> dict[str, Any] | None:
    """返回 None 表示这是一条通知（no response）。"""
    method = msg.get("method")
    msg_id = msg.get("id")
    if method is None:
        return None
    if method == "initialize":
        params = msg.get("params") or {}
        client_ver = params.get("protocolVersion")
        version = client_ver if client_ver in SUPPORTED_VERSIONS else PROTOCOL_VERSION
        return _ok(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "先用 card_repo_info 确认目标仓库，再走 "
                "card_register/card_claim/card_start/card_check/card_finish/card_clean。"
                "危险动作默认 dry-run，显式传 yes=true 才执行。"
                "空间治理：先 space_scan（只读）看分层清单，再用 space_clean 清理 "
                "GREEN 构建产物（默认 dry-run，apply=true 才移动到隔离区，不硬删）。"
            ),
        })
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return _ok(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        raw_args = params.get("arguments") or {}
        if not isinstance(raw_args, dict):
            return _ok(msg_id, _text_result("arguments 必须是 JSON 对象", is_error=True))
        result = call_tool(str(params.get("name") or ""), raw_args, default_repo, timeout)
        return _ok(msg_id, result)
    return _err(msg_id, -32601, f"Method not found: {method}")


def serve(default_repo: Path, timeout: int) -> None:
    log(f"ready: repo={default_repo} timeout={timeout}s protocol={PROTOCOL_VERSION}")
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            out = _err(None, -32700, f"Parse error: {exc}")
            sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
            continue
        try:
            response = dispatch(msg, default_repo, timeout)
        except Exception as exc:  # 不让单个坏请求打断 stdio 循环
            log(f"dispatch error: {exc!r}")
            response = _err(msg.get("id"), -32603, f"Internal error: {exc}")
        if response is None:
            continue
        sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="Cardinal — card workflow MCP server (stdio)")
    ap.add_argument("--repo", default=os.environ.get("CARDINAL_REPO", os.getcwd()),
                    help="目标仓库路径（默认 $CARDINAL_REPO 或当前目录）")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                    help=f"单个 card.py 调用超时秒数（默认 {DEFAULT_TIMEOUT}）")
    args = ap.parse_args()
    serve(Path(args.repo).expanduser().resolve(), args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

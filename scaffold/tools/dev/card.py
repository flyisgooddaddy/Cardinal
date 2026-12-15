#!/usr/bin/env python3
"""Card worktree CLI —— 一卡一 worktree/branch，提交前跑 owns 与自定义门禁.

这是 Cardinal `card init` 安装的**通用骨架**。与 Boot_Runtime 的完整版相比：

  - 状态派生、frontmatter 解析、EOL 读写都内联在本文件（零外部脚本依赖）；
  - `check` 的步骤从卡 YAML 的 `check:` 字段读，没有就只跑 owns —— 不硬编码
    任何项目专属命令（npm ci / plugin_lint / audit_gate 等由目标项目自己声明）；
  - 去掉了依赖特定 release card 与 audit 白名单的护栏。

保留的核心（card 工作流的灵魂，不可裁）：
  - claim 用 git ref + update-ref CAS（原子认领/续租/抢占）
  - register 用 refs/cards/<ID>/created CAS（建卡原子占坑）
  - worktree 隔离、owns 校验、状态回填、活 claim / 脏 worktree / 半合并护栏

安全纪律：
  - start / finish / clean 默认 dry-run，必须显式 --yes；
  - finish 只提交已暂存改动，绝不 git add -A；
  - --force 越过护栏时打印越过了什么（留痕）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
CARDS = REPO / ".workbuddy" / "cards"
TEMPLATES = HERE / "cards"
PLAN_DOCS = REPO / "docs" / "planning"
CLAIM_PREFIX = "refs/cards/"
DEFAULT_LEASE_MINUTES = 60

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(errors="replace")


# ── 最小 YAML（只支持本骨架那一种形状，不引 PyYAML） ───────────────────────
def parse_simple_yaml(text: str) -> dict:
    out: dict = {}
    key = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val.startswith("[") and val.endswith("]"):
                out[key] = [x.strip().strip('"\'') for x in val[1:-1].split(",") if x.strip()]
            elif val.startswith('"') and val.endswith('"'):
                out[key] = val[1:-1]
            elif val:
                out[key] = val
            else:
                out[key] = {} if key == "env" else []
            continue
        m = re.match(r"^\s+-\s+(.+)$", line)
        if m and key:
            if not isinstance(out.get(key), list):
                out[key] = []
            out[key].append(m.group(1).strip().strip('"\''))
            continue
        m = re.match(r"^\s+([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m and key:
            if not isinstance(out.get(key), dict):
                out[key] = {}
            out[key][m.group(1)] = m.group(2).strip().strip('"\'')
    return out


def card_config_path(card_id: str) -> Path:
    local = CARDS / f"{card_id}.yaml"
    return local if local.is_file() else TEMPLATES / f"{card_id}.yaml"


def load_card(card_id: str) -> tuple[dict, Path]:
    path = card_config_path(card_id)
    if not path.is_file():
        raise SystemExit(f"[card] 找不到配置 {path}（模板在 tools/dev/cards/，本地副本在 .workbuddy/cards/）")
    data = parse_simple_yaml(path.read_text(encoding="utf-8"))
    if data.get("id") != card_id:
        raise SystemExit(f"[card] {path.name} 的 id={data.get('id')!r}，与请求 {card_id!r} 不符")
    for needed in ("branch", "worktree"):
        if not data.get(needed):
            raise SystemExit(f"[card] {path.name} 缺 {needed}")
    return data, path


def worktree_path(data: dict) -> Path:
    raw = Path(str(data["worktree"]))
    return raw if raw.is_absolute() else (REPO / raw).resolve()


def git(*args: str, cwd: Path | None = None) -> tuple[int, str]:
    p = subprocess.run(
        ["git", "-C", str(cwd or REPO), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return p.returncode, (p.stdout + p.stderr).rstrip("\n")


def run(argv: list[str], cwd: Path | None = None) -> int:
    print("[card] $", shlex.join(argv))
    return subprocess.run(argv, cwd=str(cwd or REPO)).returncode


def worktree_paths() -> list[str]:
    code, out = git("worktree", "list", "--porcelain")
    if code != 0:
        return []
    paths = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            paths.append(line.split(" ", 1)[1])
    return paths


def same_path(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def worktree_state(wt: Path) -> str:
    return "active" if any(same_path(str(wt), p) for p in worktree_paths()) else "not-created"


# ── EOL（内联自 card 生态的 text_eol.py，防 CRLF/CRCRLF） ───────────────────
def _detect_eol(raw: bytes) -> str:
    crlf = raw.count(b"\r\n")
    return "\r\n" if crlf >= raw.count(b"\n") - crlf else "\n"


def _normalize_lf(text: str) -> str:
    return re.sub(r"\r+", "\n", re.sub(r"\r+\n", "\n", text))


def read_normalized(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    return _normalize_lf(raw.decode("utf-8")), _detect_eol(raw)


def write_with_eol(path: Path, text: str, nl: str) -> None:
    path.write_bytes(_normalize_lf(text).replace("\n", nl).encode("utf-8"))


# ── frontmatter / 状态派生（内联自 cards_status.py 的通用部分） ─────────────
def parse_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    block = text[3:end]
    rest = text[end + 4:].lstrip("\n")
    fm: dict = {}
    for ln in block.split("\n"):
        if not ln.strip() or ln.strip().startswith("#"):
            continue
        m = re.match(r"^([a-z_]+):\s*(.*)$", ln.strip())
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip()
        if raw.startswith("[") and raw.endswith("]"):
            fm[key] = [x.strip() for x in raw[1:-1].split(",") if x.strip()]
        else:
            fm[key] = raw.strip('"')
    return fm, rest


def compute_status(fm: dict) -> str:
    code = fm.get("code", "not-started")
    if code == "void":
        return "void"
    if code == "not-started":
        return "not-started"
    wiring = fm.get("wiring", "n/a")
    acceptance = fm.get("acceptance", "n/a")
    if code == "landed" and wiring in ("n/a", "wired") and acceptance in ("n/a", "accepted"):
        return "landed"
    return "partial"


def status_label(fm: dict) -> str:
    code = fm.get("code", "not-started")
    if code == "in-progress":
        return "in-progress"
    if code == "void":
        return "void"
    return {"not-started": "not-started", "partial": "partial", "landed": "landed"}[compute_status(fm)]


def collect_cards() -> list[dict]:
    cards = []
    if not PLAN_DOCS.is_dir():
        return cards
    for p in sorted(PLAN_DOCS.glob("*.md")):
        if p.name == "README.md":
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if fm.get("card"):
            cards.append({"file": p.name, "path": p, "fm": fm})
    return cards


def card_doc_path(card_id: str, root: Path | None = None) -> Path | None:
    base_root = root or REPO
    for base in (base_root / "docs" / "planning", base_root / "docs" / "design"):
        candidate = base / f"{card_id}.md"
        if candidate.is_file():
            return candidate
    # 退路：按 frontmatter 的 card 字段找（文档名可能 ≠ 卡号）
    for c in collect_cards():
        if c["fm"].get("card") == card_id:
            return c["path"]
    return None


def card_doc_status(card_id: str) -> str:
    for c in collect_cards():
        if c["fm"].get("card") == card_id:
            return status_label(c["fm"])
    return "-"


def backfill_status(card_id: str, root: Path | None = None) -> bool:
    """提交前回填卡文档：code → landed（仅当未完成），landed_at 首次写。"""
    path = card_doc_path(card_id, root)
    if path is None:
        return False
    text, nl = read_normalized(path)
    changed = False

    def repl(field: str, value: str, only_from: set[str] | None) -> str:
        nonlocal changed
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line.startswith(field + ":"):
                current = line.split(":", 1)[1].strip()
                if only_from is not None and current not in only_from:
                    return text
                if current == value:
                    return text
                lines[i] = f"{field}: {value}"
                changed = True
                return "\n".join(lines)
        return text

    text = repl("code", "landed", {"not-started", "in-progress", "partial"})
    today = datetime.now(timezone.utc).astimezone().date().isoformat()
    text = repl("landed_at", today, {"-"})
    if not changed:
        return False
    write_with_eol(path, text, nl)
    return True


def _fm_set_field(text: str, field: str, value: str) -> str:
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "---"), None)
    if start is None:
        raise SystemExit("[card] 卡文档没有 frontmatter")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise SystemExit("[card] 卡文档 frontmatter 没有收尾 ---")
    for i in range(start + 1, end):
        if lines[i].startswith(field + ":"):
            lines[i] = f"{field}: {value}"
            return "\n".join(lines)
    lines.insert(end, f"{field}: {value}")
    return "\n".join(lines)


# ── claim：git ref 做原子认领锁 ─────────────────────────────────────────────
def _claim_ref(card_id: str) -> str:
    return f"{CLAIM_PREFIX}{card_id}/claim"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _write_blob(payload: dict) -> str | None:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    p = subprocess.run(
        ["git", "-C", str(REPO), "hash-object", "-w", "--stdin"],
        input=text.encode("utf-8"), capture_output=True,
    )
    return p.stdout.decode("utf-8", "replace").strip() if not p.returncode else None


def read_claim(card_id: str) -> dict | None:
    code, sha = git("rev-parse", "--verify", _claim_ref(card_id))
    if code != 0 or not sha:
        return None
    code, raw = git("cat-file", "blob", sha)
    if code != 0:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def _claim_blob_sha(card_id: str) -> str | None:
    code, sha = git("rev-parse", "--verify", _claim_ref(card_id))
    return sha if code == 0 and sha else None


def _lease_expired(claim: dict) -> bool:
    raw = str(claim.get("lease_until") or "")
    if not raw:
        return True
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return _now_utc() >= until


def command_claim(card_id: str, agent: str, minutes: int) -> int:
    load_card(card_id)
    now = _now_utc()
    lease = now + timedelta(minutes=minutes)
    ref = _claim_ref(card_id)
    payload = {"agent": agent, "claimed_at": now.isoformat(), "lease_until": lease.isoformat()}
    new_sha = _write_blob(payload)
    if not new_sha:
        print("[card] 写 claim blob 失败", file=sys.stderr)
        return 1
    existing = read_claim(card_id)
    old_sha = _claim_blob_sha(card_id) or ""
    if existing:
        owner = str(existing.get("agent") or "?")
        if owner == agent:
            code, _ = git("update-ref", ref, new_sha, old_sha)
            if code:
                print("[card] 续租失败（并发冲突，请重试）", file=sys.stderr)
                return 1
            print(f"[card] {card_id} 已续租至 {lease.isoformat()}（agent={agent}）")
            return 0
        if not _lease_expired(existing):
            print(f"[card] {card_id} 已被 {owner} 认领，租约至 {existing.get('lease_until')}", file=sys.stderr)
            return 1
        code, _ = git("update-ref", ref, new_sha, old_sha)
        if code:
            print("[card] 抢占失败（并发冲突，请重试）", file=sys.stderr)
            return 1
        print(f"[card] {card_id} 租约已过期，{agent} 抢占成功（至 {lease.isoformat()}）")
        return 0
    code, _ = git("update-ref", ref, new_sha, "")
    if code:
        print("[card] 认领失败——已有其它 agent 抢先（并发冲突）", file=sys.stderr)
        return 1
    print(f"[card] {card_id} 认领成功（agent={agent}，租约至 {lease.isoformat()}）")
    return 0


def guard(action: str, blockers: list[str], force: bool) -> bool:
    if not blockers:
        return True
    if not force:
        print(f"[card] {action} 被护栏拦下（加 --force 可越过，越过理由会打印）：", file=sys.stderr)
        for reason in blockers:
            print(f"  · {reason}", file=sys.stderr)
        return False
    print(f"[card] --force：{action} 越过了以下护栏：")
    for reason in blockers:
        print(f"  · {reason}")
    return True


def command_release(card_id: str, agent: str, force: bool = False) -> int:
    data, _ = load_card(card_id)
    wt = worktree_path(data)
    if not guard("release", preflight(card_id, wt, agent), force):
        return 1
    claim = read_claim(card_id)
    if claim is None:
        print(f"[card] {card_id} 当前无认领")
        return 0
    owner = str(claim.get("agent") or "?")
    if owner != agent and not _lease_expired(claim):
        print(f"[card] {card_id} 由 {owner} 认领且租约未过期，{agent} 不能释放", file=sys.stderr)
        return 1
    sha = _claim_blob_sha(card_id)
    code, _ = git("update-ref", "-d", _claim_ref(card_id), sha or "")
    if code:
        print("[card] 释放失败（并发冲突，请重试）", file=sys.stderr)
        return 1
    print(f"[card] {card_id} 已释放（原 owner={owner}）")
    return 0


def claim_line(card_id: str) -> str:
    claim = read_claim(card_id)
    if claim is None:
        return "available"
    owner = str(claim.get("agent") or "?")
    until = str(claim.get("lease_until") or "?")
    state = "expired" if _lease_expired(claim) else "claimed"
    return f"{state}:{owner} (until {until})"


# ── 建卡注册（原子互斥） ────────────────────────────────────────────────────
def _created_ref(card_id: str) -> str:
    return f"{CLAIM_PREFIX}{card_id}/created"


def read_created(card_id: str) -> dict | None:
    code, sha = git("rev-parse", "--verify", _created_ref(card_id))
    if code != 0 or not sha:
        return None
    code, raw = git("cat-file", "blob", sha)
    if code != 0:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def command_register(card_id: str, agent: str) -> int:
    existing = read_created(card_id)
    if existing:
        print(f"[card] {card_id} 已由 {existing.get('agent')} 注册（{existing.get('created_at')}）", file=sys.stderr)
        return 1
    code, _ = git("cat-file", "-e", f"HEAD:tools/dev/cards/{card_id}.yaml")
    if code == 0:
        print(f"[card] {card_id} 的卡配置已在 master —— 已存在，不用注册", file=sys.stderr)
        return 1
    payload = {"agent": agent, "created_at": _now_utc().isoformat()}
    new_sha = _write_blob(payload)
    if not new_sha:
        print("[card] 写 created blob 失败", file=sys.stderr)
        return 1
    code, _ = git("update-ref", _created_ref(card_id), new_sha, "")
    if code:
        winner = read_created(card_id) or {}
        print(f"[card] {card_id} 注册失败：已被 {winner.get('agent', '?')} 抢到（并发）", file=sys.stderr)
        return 1
    print(f"[card] {card_id} 注册成功（agent={agent}）；现在可以建卡配置并提交")
    return 0


# ── owns / 改动范围 ────────────────────────────────────────────────────────
def owned(path: str, owns: list[str]) -> bool:
    p = path.rstrip("/")
    for raw in owns:
        o = raw.rstrip("/")
        if p == o or p.startswith(o + "/") or o.startswith(p + "/"):
            return True
    return False


def changed_paths(cwd: Path | None = None) -> list[str]:
    code, out = git("status", "--porcelain", cwd=cwd)
    if code != 0:
        return []
    paths = []
    for ln in out.splitlines():
        m = re.match(r"^.. (.+)$", ln)
        if m:
            paths.append(m.group(1).split(" -> ")[-1])
    return paths


def check_owns(data: dict, strict: bool, cwd: Path | None = None) -> int:
    owns = data.get("owns") or []
    if not owns:
        print("[card] 卡未声明 owns，跳过所有权检查（建议补上）")
        return 0
    outside = [p for p in changed_paths(cwd) if not owned(p, owns)]
    if not outside:
        print(f"[card] ownership OK —— 改动都在 owns 内（{len(owns)} 条）")
        return 0
    print(f"[card] owns 之外的改动（{cwd or REPO}）：")
    for p in outside:
        print("  -", p)
    return 1 if strict else 0


# ── list / status ──────────────────────────────────────────────────────────
def command_list() -> int:
    paths: dict[str, Path] = {}
    for base in (TEMPLATES, CARDS):
        if base.is_dir():
            for path in base.glob("*.yaml"):
                paths.setdefault(path.stem, path)
    if not paths:
        print("[card] tools/dev/cards/ 与 .workbuddy/cards/ 都没有卡配置")
        return 0
    for card_id in sorted(paths):
        data = parse_simple_yaml(paths[card_id].read_text(encoding="utf-8"))
        wt = worktree_path(data)
        print(f"{card_id:<24} {data.get('branch', '?'):<32} {card_doc_status(card_id):<14} "
              f"{claim_line(card_id):<44} {worktree_state(wt):<12} {wt}")
    return 0


def command_status(card_id: str) -> int:
    data, path = load_card(card_id)
    wt = worktree_path(data)
    print(f"[card] {card_id}  config={path}")
    print(f"[card] branch={data['branch']} base={data.get('base', 'master')}")
    print(f"[card] worktree={wt} exists={wt.is_dir()}")
    print(f"[card] 进度={card_doc_status(card_id)}（卡文档 frontmatter）")
    claim = read_claim(card_id)
    print(f"[card] claim: {claim_line(card_id) if claim else 'available（施工前先 card claim）'}")
    _, listing = git("worktree", "list")
    print(listing or "[card] git worktree list 为空")
    return check_owns(data, strict=False, cwd=wt if wt.is_dir() else None)


# ── start / check / finish / clean / void / dependents ─────────────────────
def command_start(card_id: str, base: str, yes: bool, agent: str | None = None, force: bool = False) -> int:
    data, _ = load_card(card_id)
    wt = worktree_path(data)
    branch = str(data["branch"])
    claim = read_claim(card_id)
    if claim and not _lease_expired(claim):
        owner = str(claim.get("agent") or "?")
        if not agent or owner != agent:
            if not force:
                print(f"[card] {card_id} 正被 {owner} 认领（租约至 {claim.get('lease_until')}）—— 先 claim 或让对方 release", file=sys.stderr)
                return 1
            print(f"[card] --force：越过 {owner} 的活租约")
    argv = ["git", "worktree", "add", "-b", branch, str(wt), base]
    if not yes:
        print("[card] dry-run，未执行。加 --yes 真跑。")
        print("[card] 将执行:", shlex.join(argv))
        return 0
    code, _ = git("rev-parse", "--verify", f"refs/heads/{branch}")
    if code == 0:
        raise SystemExit(f"[card] 分支 {branch} 已存在，不覆盖")
    if wt.exists():
        raise SystemExit(f"[card] worktree 路径已存在：{wt}")
    rc = run(argv)
    if rc:
        return rc
    for env, val in (data.get("env") or {}).items():
        raw = str(val)
        target = wt / raw if ("/" in raw or "\\" in raw or raw.startswith(".")) else raw
        if raw.startswith(".tmp/"):
            target.parent.mkdir(parents=True, exist_ok=True)
        print(f"export {env}={target}")
    return 0


def command_check(card_id: str, strict: bool, yes: bool) -> int:
    """owns 检查 + 卡配置里声明的自定义步骤（check: [...]）。没有 check 字段就只跑 owns。"""
    data, _ = load_card(card_id)
    wt = worktree_path(data)
    cwd = wt if wt.is_dir() else None
    rc = check_owns(data, strict, cwd=cwd)
    if rc:
        return rc
    steps = [list(s) for s in (data.get("check") or [])]
    if not steps:
        print("[card] 卡未声明 check 步骤，只跑了 owns 检查")
        return 0
    if not yes:
        print("[card] dry-run，以下步骤未执行：")
        for s in steps:
            print("  -", shlex.join(s))
        return 0
    for s in steps:
        if run(s, cwd=cwd):
            print(f"[card] check 失败于：{shlex.join(s)}", file=sys.stderr)
            return 1
    print(f"[card] {card_id} check 全绿")
    return 0


def command_finish(card_id: str, message: str, yes: bool, agent: str | None = None, force: bool = False) -> int:
    data, _ = load_card(card_id)
    wt = worktree_path(data)
    if not guard("finish", preflight(card_id, wt, agent, allow_dirty=True), force):
        return 1
    cwd = wt if wt.is_dir() else None
    _, staged = git("diff", "--cached", "--name-only", cwd=cwd)
    if not staged:
        raise SystemExit("[card] 没有已暂存改动；先自己 git add 明确范围（脚本不替你 add -A）")
    doc = card_doc_path(card_id, cwd)
    doc_rel = str(doc.relative_to(cwd)).replace("\\", "/") if doc else ""
    outside = [p for p in staged.splitlines()
               if not owned(p, data.get("owns") or []) and p.rstrip("/") != doc_rel]
    if outside:
        print("[card] 暂存区有 owns 之外的文件，拒绝提交：", file=sys.stderr)
        for p in outside:
            print("  -", p, file=sys.stderr)
        return 1
    argv = ["git", "commit", "-m", message, "-m", f"card: {card_id}"]
    if not yes:
        print("[card] dry-run:", shlex.join(argv))
        return 0
    if backfill_status(card_id, cwd) and doc_rel:
        rc, out = git("add", "--", doc_rel, cwd=cwd)
        if rc:
            print(f"[card] 卡文档暂存失败：{out}", file=sys.stderr)
            return 1
        print(f"[card] 已回填状态到 {doc_rel}")
    return run(argv, cwd=cwd)


def clean_blockers(card_id: str, wt: Path, agent: str | None = None, *, ignore_dirty: bool = False) -> list[str]:
    blockers: list[str] = []
    claim = read_claim(card_id)
    if claim and not _lease_expired(claim):
        owner = str(claim.get("agent") or "?")
        if not agent or owner != agent:
            blockers.append(f"{card_id} 正被 {owner} 认领（租约至 {claim.get('lease_until')}）—— 对方可能正在施工")
    if wt.is_dir() and not ignore_dirty:
        code, out = git("status", "--porcelain", cwd=wt)
        if code == 0 and out.strip():
            blockers.append(f"worktree 有未提交改动（{len(out.splitlines())} 行）—— 有人在施工？")
    return blockers


def merge_blockers() -> list[str]:
    blockers: list[str] = []
    code, _ = git("rev-parse", "--verify", "MERGE_HEAD")
    if code == 0:
        return ["主仓库 merge 未完成（MERGE_HEAD 存在）—— 先把 merge 做完"]
    code, status = git("status", "--porcelain")
    if code == 0:
        conflicts = [ln for ln in status.splitlines() if ln[:2].strip() in {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}]
        if conflicts:
            blockers.append(f"主仓库有 {len(conflicts)} 处未解决冲突（UU/AA…）—— 先解冲突")
    return blockers


def preflight(card_id: str, wt: Path, agent: str | None = None, *, allow_dirty: bool = False) -> list[str]:
    blockers = clean_blockers(card_id, wt, agent, ignore_dirty=allow_dirty)
    blockers.extend(merge_blockers())
    return blockers


def command_clean(card_id: str, yes: bool, force: bool = False, agent: str | None = None) -> int:
    data, _ = load_card(card_id)
    wt = worktree_path(data)
    if not guard("clean", preflight(card_id, wt, agent), force):
        return 1
    argv = ["git", "worktree", "remove", str(wt)]
    if not yes:
        print("[card] dry-run:", shlex.join(argv))
        return 0
    return run(argv)


def command_void(card_id: str, reason: str, superseded_by: str | None) -> int:
    doc = card_doc_path(card_id, REPO)
    if doc is None:
        print(f"[card] 找不到 {card_id} 的卡文档", file=sys.stderr)
        return 1
    text, nl = read_normalized(doc)
    fm, _ = parse_frontmatter(text)
    if fm.get("code") == "void":
        print(f"[card] {card_id} 已是 void")
        return 0
    text = _fm_set_field(text, "code", "void")
    text = _fm_set_field(text, "void_reason", reason)
    if superseded_by:
        text = _fm_set_field(text, "superseded_by", superseded_by)
    write_with_eol(doc, text, nl)
    print(f"[card] {card_id} 已标记 void：{reason}（只改文档、没 commit）")
    return 0


def command_dependents(card_id: str) -> int:
    hits = []
    for c in collect_cards():
        deps = c["fm"].get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        if card_id in deps:
            hits.append(c)
    if not hits:
        print(f"[card] 没有卡依赖 {card_id}")
        return 0
    print(f"[card] 依赖 {card_id} 的卡（{len(hits)}）：")
    for c in hits:
        print(f"  · {c['fm'].get('card')}  {status_label(c['fm'])}  ({c['file']})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Card worktree CLI (Cardinal skeleton)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p = sub.add_parser("status"); p.add_argument("id")
    p = sub.add_parser("start"); p.add_argument("id")
    p.add_argument("--base", default="master"); p.add_argument("--yes", action="store_true")
    p.add_argument("--agent"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("check"); p.add_argument("id")
    p.add_argument("--strict-owns", action="store_true"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("finish"); p.add_argument("id")
    p.add_argument("--message", required=True); p.add_argument("--yes", action="store_true")
    p.add_argument("--agent"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("clean"); p.add_argument("id")
    p.add_argument("--yes", action="store_true"); p.add_argument("--force", action="store_true"); p.add_argument("--agent")
    p = sub.add_parser("claim"); p.add_argument("id")
    p.add_argument("--agent", required=True); p.add_argument("--minutes", type=int, default=DEFAULT_LEASE_MINUTES)
    p = sub.add_parser("release"); p.add_argument("id")
    p.add_argument("--agent", required=True); p.add_argument("--force", action="store_true")
    p = sub.add_parser("register"); p.add_argument("id"); p.add_argument("--agent", required=True)
    p = sub.add_parser("void"); p.add_argument("id"); p.add_argument("--reason", required=True); p.add_argument("--superseded-by", dest="superseded_by")
    p = sub.add_parser("dependents"); p.add_argument("id")
    args = ap.parse_args()
    if args.cmd == "list": return command_list()
    if args.cmd == "status": return command_status(args.id)
    if args.cmd == "start": return command_start(args.id, args.base, args.yes, args.agent, args.force)
    if args.cmd == "check": return command_check(args.id, args.strict_owns, args.yes)
    if args.cmd == "finish": return command_finish(args.id, args.message, args.yes, args.agent, args.force)
    if args.cmd == "clean": return command_clean(args.id, args.yes, args.force, args.agent)
    if args.cmd == "claim": return command_claim(args.id, args.agent, args.minutes)
    if args.cmd == "release": return command_release(args.id, args.agent, args.force)
    if args.cmd == "register": return command_register(args.id, args.agent)
    if args.cmd == "void": return command_void(args.id, args.reason, args.superseded_by)
    if args.cmd == "dependents": return command_dependents(args.id)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

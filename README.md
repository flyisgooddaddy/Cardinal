# Cardinal

**把 card 施工工作流变成 MCP 工具，交给外部 Agent 用。**

Cardinal 是一个 stdio MCP server。它把目标仓库里的 `tools/dev/card.py` 暴露成 12 个 MCP 工具，让 Codex / OpenCode / WorkBuddy 这类外部 Agent 能直接注册卡、原子认领、建 worktree、跑门禁、提交回填——而不需要记住 CLI 参数，也不需要每个 Agent 各自实现一套施工协议。

## 它是什么，不是什么

- **是**：一个薄协议适配器。JSON-RPC ↔ CLI 参数映射，仅此而已。
- **不是**：card 逻辑的第二份实现。claim 的 CAS、`refs/cards/<ID>/claim` 租约、worktree 隔离、owns 校验、状态回填——全部只在目标仓库的 `card.py` 里。Cardinal 不缓存、不复制、不改写任何状态。
- **不是**：Boot_Runtime 的产品插件，也不随产品包分发。它是**开发者侧工具**，挂在外部 Agent 上，服务的是"写代码这件事"本身。

这条边界是刻意的：claim 状态只有一个真相源（git ref），逻辑只有一个实现（card.py）。Cardinal 若自己判断"这张卡能不能认领"，就是又在造第二份真相——正是项目契约反复警告的那种错误。

## 工具清单

| 工具 | 作用 | 副作用 |
|---|---|---|
| `card_repo_info` | 探针：确认目标仓库、分支、card.py、claim 租约 | 只读 |
| `card_list` | 列出全部卡与派生状态 | 只读 |
| `card_status` | 单卡状态 | 只读 |
| `card_register` | 原子注册新卡（CAS 占坑） | 写 ref |
| `card_claim` | 认领 / 续租 / 过期抢占（CAS） | 写 ref |
| `card_release` | 释放认领 | 删 ref |
| `card_start` | 建 worktree + 分支 | **默认 dry-run** |
| `card_check` | 跑契约门禁（含 `npm run ci`） | **默认 dry-run** |
| `card_finish` | 提交已暂存改动并回填状态 | **默认 dry-run** |
| `card_clean` | 清理 worktree + 分支 | **默认 dry-run** |
| `card_void` | 作废卡（标记，非删除） | 改文档 |
| `card_dependents` | 依赖传播查询 | 只读 |

`start` / `check` / `finish` / `clean` 必须显式传 `yes: true` 才真执行。不传就是 dry-run——Agent 误调不会建分支、不会提交、不会删 worktree。

## 接线

把 `examples/mcp-config.json` 里的路径改成实际位置，放进对应 Agent 的 MCP 配置：

```json
{
  "mcpServers": {
    "cardinal": {
      "command": "python",
      "args": ["C:/Users/波波/Desktop/cardinal/cardinal.py"],
      "env": { "CARDINAL_REPO": "C:/Users/波波/Desktop/Boot_Runtime1.0" }
    }
  }
}
```

`CARDINAL_REPO` 也可用 `--repo` 参数替代。单次工具调用还能传 `repo` 字段覆盖，便于一个 server 服务多个采用 card 工作流的仓库。

零第三方依赖：只用 Python 标准库，MCP stdio 协议手写实现。不需要 `pip install`。

## 典型流程

```text
Agent 连上 → card_repo_info（确认目标对不对）
           → card_register X-CARD --agent codex
           → 写 YAML + 卡文档，提交
           → card_claim X-CARD --agent codex
           → card_start X-CARD --agent codex {yes:true}
           → 施工…… git add 明确范围
           → card_check X-CARD {yes:true}
           → card_finish X-CARD --message "feat: x" {yes:true}
           → card_clean X-CARD {yes:true}
```

## 测试

```bash
python -m unittest test_cardinal -v
```

17 个测试：协议层 / 参数映射 / schema 约束单测，加只读真连与目标不存在的错误路径，再加一次完整 stdio 端到端握手 + 工具调用。测试刻意不触发 claim/start/finish 的副作用——那些必须由人在目标仓库里显式验证。

## 已知边界

- 租约是协作约定，不是安全边界：恶意 Agent 手工删 ref 挡不住。
- `card_clean` 真删 worktree 时会触发本机 safe-delete shim，目标仓库需自备 `.git` 备份与防护。Cardinal 不代替目标仓库做这件事。
- 一个 server 进程服务一个默认仓库；多仓库靠工具调用里的 `repo` 字段切换。

## 命名

Cardinal —— card 工作流之"枢机"。枢机在主教团里承担选举与枢纽职责，正好对应它在多 Agent 施工里的位置：不是干活的人，是让干活的人按规矩来的那一层。

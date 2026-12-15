# Cardinal

**The card work workflow, exposed as MCP tools for external agents.**

Cardinal is a stdio MCP server. It exposes the `tools/dev/card.py` of a target
repository as 13 MCP tools, so external agents such as Codex, OpenCode, and
WorkBuddy can register cards, claim them atomically, create worktrees, run
gates, and commit with status backfill — without memorizing CLI flags or
reimplementing the workflow per agent. It can also **install** the workflow
into a brand-new repo (`card_init`), so it works on projects that never heard
of Boot_Runtime.

## What it is, and what it is not

- **It is** a thin protocol adapter. JSON-RPC ↔ CLI argument mapping, nothing more.
- **It is not** a second implementation of the card logic. Claim CAS, the
  `refs/cards/<ID>/claim` lease, worktree isolation, owns checks, and status
  backfill all live only in the target repository's `card.py`. Cardinal never
  caches, copies, or rewrites state.
- **It is not** a product plugin of Boot_Runtime, nor is it shipped with the
  product. It is a developer-side tool, attached to an external agent, serving
  the act of writing code itself.

The boundary is deliberate: claim state has one source of truth (git ref), and
the logic has one implementation (`card.py`). If Cardinal started deciding
"whether this card can be claimed" on its own, it would create a second source
of truth — exactly the mistake the project contract warns against.

## Install

Two ways to wire Cardinal into an agent:

**Automatic (recommended)** — the installer detects the agent's config path,
format, and the correct Python interpreter, then writes one `cardinal` entry.
Dry-run by default; add `--apply` to write.

```bash
python installer.py --agent codex      --repo /path/to/project   # preview
python installer.py --agent codex      --repo /path/to/project --apply
python installer.py --agent all        --apply                  # all detected agents
python installer.py --agent workbuddy  --uninstall --apply
```

Supported agents and the config format each uses:

| Agent | Config file | Entry shape |
|---|---|---|
| Codex | `~/.codex/config.toml` | `[mcp_servers.cardinal]`, `command` string |
| WorkBuddy | `~/.workbuddy/mcp.json` | `mcpServers.cardinal`, `command` + `args` + `env` |
| OpenCode | `~/.config/opencode/opencode.json` (or `~/.opencode/opencode.json`) | `mcp.servers.cardinal`, `type: local`, `command` array |

The installer is idempotent (skips an existing entry), backs up the config to
`<name>.cardinal.bak` before writing, and never touches a project repository.
`--force` replaces an existing `cardinal` entry. Use `--uninstall` to remove it.

**Manual** — see [Wiring](#wiring) below.

**Package install (optional)** — for a stable `cardinal` command instead of
`python cardinal.py`:

```bash
pip install -e .          # or: pip install .
cardinal --repo /path/to/project
cardinal-install --agent codex --apply
```

Even without any install, Cardinal itself is standard library only — no
third-party packages at runtime. The package just adds console scripts.

## Version

The single source of truth is `[project].version` in `pyproject.toml`.
`cardinal.py` reads it at import time (stdlib `tomllib`, regex fallback on
Python < 3.11) and reports it in the MCP handshake. `FALLBACK_VERSION` is only
used for source-single-file distribution and is asserted equal to pyproject in
the test suite, so the two cannot drift silently.

## Requirements

Every tool call resolves to `<target-repo>/tools/dev/card.py`, so the target
repo must have the card workflow installed. Two ways to get there:

- **Existing project already using cards** — point `CARDINAL_REPO` at it.
- **Fresh project** — call `card_init` once. It copies a self-contained,
  generic `card.py` (plus card/doc templates) into the repo. After that all
  `card_*` tools work, with no Boot_Runtime anywhere on the machine.

`card_repo_info` shows `card.py: MISSING` until the workflow is installed.
`card_init` is idempotent (add-only, never overwrites), so it is safe to rerun.

The installed `card.py` is a **generic skeleton**, not a copy of Boot_Runtime's
full CLI. Core mechanics are identical (git-ref CAS claims, leases, atomic
registration, worktree isolation, owns checks, status backfill, guards), but
project-specific gates are not hardcoded: `check` reads commands from the
card's `check:` field, so each project declares its own (`pytest`, `npm ci`,
etc.). Boot_Runtime's openwriter probing, fixed release card, and audit gate
are deliberately absent.

## Tools

| Tool | Purpose | Side effects |
|---|---|---|
| `card_init` | Install the generic card skeleton into a target git repo | writes files (add-only, idempotent) |
| `card_repo_info` | Probe: target repo, branch, card.py, claim leases | read-only |
| `card_list` | List all cards and derived state | read-only |
| `card_status` | State of one card | read-only |
| `card_register` | Atomically register a new card (CAS) | writes ref |
| `card_claim` | Claim / renew / take over an expired lease (CAS) | writes ref |
| `card_release` | Release a claim | deletes ref |
| `card_start` | Create worktree + branch | **dry-run by default** |
| `card_check` | Run contract gates (incl. `npm run ci`) | **dry-run by default** |
| `card_finish` | Commit staged changes and backfill status | **dry-run by default** |
| `card_clean` | Remove worktree + branch | **dry-run by default** |
| `card_void` | Void a card (mark, not delete) | edits document |
| `card_dependents` | Dependency propagation query | read-only |

`start` / `check` / `finish` / `clean` require an explicit `yes: true` to
execute. Without it they only print what they would do — a mistaken agent call
cannot create a branch, commit, or delete a worktree.

## Wiring

Drop this into the agent's MCP config, replacing both paths (see
`examples/mcp-config.json`):

```json
{
  "mcpServers": {
    "cardinal": {
      "command": "python",
      "args": ["<path-to-cardinal>/cardinal.py"],
      "env": { "CARDINAL_REPO": "<path-to-target-repo>" }
    }
  }
}
```

`CARDINAL_REPO` can be replaced by `--repo`. A single call may also pass a
`repo` field to override it, so one server can serve several card-workflow
repositories.

## Typical flow (fresh project)

```text
agent connects → card_init               (once: install the skeleton)
               → card_repo_info          (confirm the target)
               → copy _TEMPLATE.yaml / _TEMPLATE.md to your card id, fill in, commit
               → card_register X-CARD --agent codex
               → write YAML + card doc, commit
               → card_claim X-CARD --agent codex
               → card_start X-CARD --agent codex {yes:true}
               → ... work ... git add with an explicit scope
               → card_check X-CARD {yes:true}
               → card_finish X-CARD --message "feat: x" {yes:true}
               → card_clean X-CARD {yes:true}
```

## Tests

```bash
python -m unittest test_cardinal test_installer -v
```

32 tests: protocol layer, argument mapping, schema constraints; a read-only
live connection plus the missing-card error path; a full stdio handshake →
tool-call round trip. Init tests build a throwaway git repo, install the
skeleton, and run register → claim → status → release end to end — proving
Cardinal is independent of Boot_Runtime. Installer tests use a temporary HOME
and cover all three config formats, idempotent skip, `--force` section
replacement, uninstall, dry-run, and version single-source. The tests
deliberately avoid start/finish/clean side effects (worktree/branch creation)
and never touch the real agent configs.

## Known limits

- A lease is a collaboration convention, not a security boundary: a malicious
  agent can delete the ref by hand.
- A real `card_clean` delete may trip the local safe-delete shim; the target
  repository must provide its own `.git` backup and guard. Cardinal does not
  do this on its behalf.
- One server process serves one default repository; switch repositories via
  the `repo` field on individual calls.

## Name

Cardinal — the "principle" of the card workflow. Cardinals elect and mediate
in the college of bishops; likewise this layer does not do the construction
work, it is the layer that keeps the workers in line.

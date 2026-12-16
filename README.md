# Cardinal

**A development substrate built on cards + git — for any project, driven by any agent.**

Cardinal is a stdio MCP server (plus a small installer). It exposes a target
repository's card workflow (`tools/dev/card.py`) as 15 MCP tools, so any agent
can register cards, claim them atomically, create worktrees, run gates, and
commit with status backfill — without memorizing CLI flags or reimplementing
the workflow for each agent.

It can also install the workflow into a brand-new repository (`card_init`), so
it works on any project, whether or not that project has used cards before.

Cardinal is not tied to any specific product, project, or agent. Its end goal
is to be a development base for building anything: cards define the work, git
refs hold the truth, worktrees isolate execution, and agents plug in through
MCP.

## What it is, and what it is not

- **It is** a thin protocol adapter and a project bootstrapper. JSON-RPC ↔ CLI
  argument mapping, nothing more.
- **It is not** a second implementation of the card logic. Claim CAS, the
  `refs/cards/<ID>/claim` lease, worktree isolation, owns checks, and status
  backfill all live only in the target repository's `card.py`. Cardinal never
  caches, copies, or rewrites state.
- **It is not** a plugin of any product, nor is it shipped inside one. It is
  developer-side infrastructure, attached to whichever agent or project needs
  it, serving the act of writing code itself.

The boundary is deliberate: claim state has one source of truth (git ref), and
the logic has one implementation (`card.py`). If Cardinal started deciding
"whether this card can be claimed" on its own, it would create a second source
of truth — exactly the mistake the card contract warns against.

## Why

Picture several agents asked to work on the same repository at the same time.
Nothing in git, and nothing in an issue tracker, stops two of them from
picking up the same task, editing the same files in the same working tree, or
pushing half-finished work onto the main branch. The tools normally used to
coordinate work — Issues, task boards, chat messages, an agent's own to-do
list — all record *intent*: who is supposed to do what. None of them constrain
*execution*: who actually holds the task right now, which directory each agent
is writing in, or whether a change is ready to land.

That gap is not hypothetical. It surfaces as duplicated work, overwritten
files, a broken main branch, and "I thought you were handling that" — above
all when the agents are independent, running concurrently, and unable to see
each other's uncommitted state. The more agents share one repository, the more
these failure modes multiply, and adding more status fields does not fix any
of them.

Cardinal exists to close that gap at the repository level. It gives agents a
small shared protocol — claim a card before starting, work in an isolated
worktree, keep edits inside the declared scope, hand off to main through a
clean gate — so parallel work has explicit rules instead of assumptions.
Issues and boards still describe *what* needs doing; Cardinal coordinates
*how concurrent agents actually do it* inside the repo.

The hard constraint is that none of this becomes a second source of truth or
a new gatekeeper. The rules live in the target repository's `card.py` and in
git primitives; Cardinal only makes them reachable from any agent over MCP.
That is why the same workflow works across projects and agents, and why it can
be installed into a repository that has never used cards before.

## Install

Two ways to wire Cardinal into an agent:

**Automatic (recommended)** — the installer detects the agent's MCP config
location and format, then writes one `cardinal` entry. Dry-run by default; add
`--apply` to write.

```bash
python installer.py --agent <preset> --repo /path/to/project   # preview
python installer.py --agent <preset> --repo /path/to/project --apply
python installer.py --agent all        --apply                 # all detected agent configs
python installer.py --agent <preset> --uninstall --apply
```

Supported MCP config formats (the installer adapts the entry shape to each;
config locations are auto-detected):

| Format | Entry shape |
|---|---|
| TOML `[mcp_servers.*]` | `[mcp_servers.cardinal]`, `command` string |
| JSON `mcpServers` | `mcpServers.cardinal`, `command` + `args` + `env` |
| JSON `mcp.servers` | `mcp.servers.cardinal`, `type: local`, `command` array |

The installer is idempotent (skips an existing entry), backs up the config to
`<name>.cardinal.bak` before writing, and never touches a project repository.
`--force` replaces an existing `cardinal` entry. Use `--uninstall` to remove it.

**Manual** — see [Wiring](#wiring) below.

**Package install (optional)** — for a stable `cardinal` command instead of
`python cardinal.py`:

```bash
pip install -e .          # or: pip install .
cardinal --repo /path/to/project
cardinal-install --agent <preset> --apply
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
  `card_*` tools work, with no dependency on any particular product or project.

`card_repo_info` shows `card.py: MISSING` until the workflow is installed.
`card_init` is idempotent (add-only, never overwrites), so it is safe to rerun.

The installed `card.py` is a **generic skeleton**, not a copy of a full
product-specific CLI. Core mechanics are identical (git-ref CAS claims, leases,
atomic registration, worktree isolation, owns checks, status backfill, guards),
but project-specific gates are not hardcoded: `check` reads commands from the
card's `check:` field, so each project declares its own (`pytest`, `npm ci`,
etc.). Product-specific probing, fixed cards, and audit gates are deliberately
absent — the base stays neutral so any project can adopt it.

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
| `card_check` | Run project-declared contract gates | **dry-run by default** |
| `card_finish` | Commit staged changes and backfill status | **dry-run by default** |
| `card_clean` | Remove worktree + branch | **dry-run by default** |
| `card_void` | Void a card (mark, not delete) | edits document |
| `card_dependents` | Dependency propagation query | read-only |
| `space_scan` | Scan dev-space usage across all worktrees, tiered | **read-only** |
| `space_clean` | Move GREEN build artifacts to quarantine | **dry-run by default** |

`start` / `check` / `finish` / `clean` require an explicit `yes: true` to
execute. Without it they only print what they would do — a mistaken agent call
cannot create a branch, commit, or delete a worktree.

## Developer-space hygiene

Long-running card workflows accumulate build artifacts in every worktree —
`target/`, `node_modules/`, `dist-*`, caches — and a project can grow from a few
GB to tens of GB. Two tools handle this without ever deleting user data:

- **`space_scan`** (read-only) walks the target repo and all its worktrees and
  reports a three-tier inventory:
  - **GREEN** — regenerable build artifacts (safe to reclaim);
  - **YELLOW** — finished worktrees (reported only; clean them with `card clean`,
    whose logic stays in the target repo's `card.py`);
  - **RED** — `.git`, `.workbuddy`, `workspace`, source, card docs (**never touched**).
- **`space_clean`** takes explicit GREEN paths from a scan. Default is dry-run;
  `apply: true` moves them via same-drive `os.rename` into
  `<repo-parent>/.cardinal-quarantine/<timestamp>/`. **Nothing is hard-deleted** —
  no `rm`/`rmtree`/`unlink`, so the host's safe-delete mechanism is never
  triggered and the move is reversible. RED or out-of-scope paths are rejected
  outright.

A typical reclaim: `space_scan` → pick GREEN paths → `space_clean(apply=false)`
to review the plan → `space_clean(apply=true)` → verify → empty the quarantine
yourself when ready.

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
               → card_register X-CARD --agent <agent>
               → write YAML + card doc, commit
               → card_claim X-CARD --agent <agent>
               → card_start X-CARD --agent <agent> {yes:true}
               → ... work ... git add with an explicit scope
               → card_check X-CARD {yes:true}
               → card_finish X-CARD --message "feat: x" {yes:true}
               → card_clean X-CARD {yes:true}
```

## Tests

```bash
python -m unittest test_cardinal test_installer test_hygiene -v
```

43 tests: protocol layer, argument mapping, schema constraints; init tests
build a throwaway git repo, install the skeleton, and run register → claim →
status → release end to end — proving Cardinal is fully self-contained and
project-agnostic. Installer tests use a temporary HOME and cover all supported
config formats, idempotent skip, `--force` section replacement, uninstall,
dry-run, and version single-source. Hygiene tests cover tier classification
(including nested red paths), scan read-only-ness, red-path rejection, dry-run,
quarantine moves and idempotence — all in throwaway repos. The tests
deliberately avoid start/finish/clean side effects (worktree/branch creation)
and never touch real agent configs.

Four optional live tests (read-only repo probe and a full stdio handshake)
run only when `CARDINAL_TEST_REPO` points at a real card-workflow repository;
otherwise they are skipped, so the suite binds to no particular project and
passes anywhere.

## Guarantees and limits

Cardinal is a thin adapter over the target repo's `card.py`; it adds no
enforcement of its own. The difference between recorded intent and coordinated
execution matters here: Issues and task boards record what someone intends to
do, while this workflow coordinates who is actually writing, where, and
whether it can land. What it can and cannot promise splits into three tiers.

**Guaranteed by git primitives (verifiable):**

- Claim ownership is decided by `git update-ref <ref> <new> <old>` (CAS). When
  protocol-following agents go through the `card.py` claim flow, exactly one
  succeeds in competing for the same claim; within that flow, an expired lease
  is the only way a different agent can take it over. Editing the git ref
  directly still bypasses this — see Not guaranteed below.
- `git worktree add` gives each card an independent directory and branch,
  reducing (not eliminating) the risk of agents overwriting a shared working
  tree.

**Checked at the workflow entry point (not enforced):**

- `owns` checks, active-claim guards, and dirty-worktree guards run inside
  `card.py` when a tool is called. They inspect current state and may refuse
  that call. They are not filesystem-level constraints, and whether they act
  as a hard gate depends on the integration — specifically on whether callers
  are prevented from reaching the underlying git / filesystem by other paths.
- `start` / `check` / `finish` / `clean` are dry-run by default at the MCP
  layer; an agent must pass `yes: true` to execute (see [Tools](#tools)).

**Not guaranteed:**

- An agent that bypasses the tools — running git directly (`update-ref -d`,
  pushing to the main branch) or editing files outside the workflow — can
  defeat the entire flow. A lease is a collaboration convention, not a
  security boundary. Cardinal does not make a careless or hostile agent
  harmless.
- GitHub Issues and task boards remain usable for recording requirements,
  status, and traceability. Cardinal complements them with in-repository
  execution coordination; it does not replace them and adds no second source
  of truth.

### Operational limits

- A real `card_clean` delete may trip the host's safe-delete mechanism; the
  target repository must provide its own `.git` backup and guard. Cardinal does
  not do this on its behalf. (`space_clean` avoids this entirely by only renaming.)
- `space_scan` computes real sizes by walking artifact directories, so on a
  project with many worktrees it can take ~20s. It is read-only and intended
  for on-demand use, not continuous monitoring.
- `space_clean` moves GREEN artifacts but does not free disk space until the
  quarantine is emptied — emptying it is a deliberate manual step, so an agent
  can never irreversibly delete build state.
- One server process serves one default repository; switch repositories via
  the `repo` field on individual calls.

## Name

Cardinal — the "principle" of the card workflow. Cardinals elect and mediate
in the college of bishops; likewise this layer does not do the construction
work, it coordinates the workers — by convention, not by force.

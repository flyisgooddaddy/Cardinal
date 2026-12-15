# Cardinal

**The card work workflow, exposed as MCP tools for external agents.**

Cardinal is a stdio MCP server. It exposes the `tools/dev/card.py` of a target
repository as 12 MCP tools, so external agents such as Codex, OpenCode, and
WorkBuddy can register cards, claim them atomically, create worktrees, run
gates, and commit with status backfill — without memorizing CLI flags or
reimplementing the workflow per agent.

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

## Requirements

Cardinal is standalone (standard library only, no `pip install`), but it does
**not** carry the card workflow with it. Every tool call resolves to
`<target-repo>/tools/dev/card.py`. A target repository must already have:

- `tools/dev/card.py` plus its sibling scripts (`cards_status.py`,
  `card_status_backfill.py`);
- card templates under `tools/dev/cards/` and local overrides under
  `.workbuddy/cards/`;
- card documents under `docs/planning/` with the expected frontmatter;
- a git repo whose `refs/cards/*` can hold claim leases.

Point Cardinal at a plain project with none of the above and
`card_repo_info` reports `card.py: MISSING`; the other tools return
"target repository has no tools/dev/card.py". Cardinal is a **remote control
for an existing card workflow**, not a scaffold that installs one.

## Tools

| Tool | Purpose | Side effects |
|---|---|---|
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

## Typical flow

```text
agent connects → card_repo_info          (confirm the target)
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
python -m unittest test_cardinal -v
```

17 tests: unit tests for the protocol layer, argument mapping, and schema
constraints; a read-only live connection to a target repo plus the missing-card
error path; and a full stdio handshake → tool-call round trip. The tests
deliberately avoid the side effects of claim/start/finish — those must be
verified by a human against the target repository.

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

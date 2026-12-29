# Pm Orchestration

Part of the PLATE agent operating rules (formerly in `AGENTS.md`). The always-loaded core is [AGENTS.md](../AGENTS.md).

## Project Manager / Orchestration Guidance (#660 / #662)

When PLATE signals are present, long-running coordination prefers the **Project Manager** stack above raw AutonomyEngine loops:

1. `plate_what_next` / `gh plate what-next` for the next process step (open PRs → budget gates → PM → ready issues).
2. `plate_pm_status` / `plate_pm_run_cycle` (dry-run first when risk unknown) to assign work to persona team agents within budget and open checkpoints.
3. Delegated implement/bug work opens feature/bug loops; design/research opens #632 artifact proposals; fleet handoffs (#644) accept into the same surfaces.
4. Humans keep judgment at checkpoints, high-risk paths, and external Tasks. Drivers: prefer `driver:human` / `driver:agent` / `driver:collaborative` labels when present; do not force-push human-driven work.
5. Browser dashboard (#661) is out of scope for default agents — TUI `ask_user_question` + feed is the current surface.

Design detail: `docs/design/pm-orchestrator-architecture-and-browser.md`. Quiet ops and USAGE REPORT rules still apply.

## Durable queue locking (#1605)

Several processes may use the PM queue at once. `queue.json` is the truth; each
`ProjectManager` holds a copy that it re-reads before acting.

**Writing the queue**

- Every write goes through `_queue_txn`, one read-modify-write under
  `queue.json.lock`. The lock is exclusive and not re-entrant: do not nest
  transactions, and do not call fleet, loop, or other external code inside one.
- `_save_queue` writes only what this instance changed. Edits to different fields of
  one row are combined. If two processes changed the same field, or the row's status
  has moved on, the version on disk wins.
- A row removed by another process stays removed. Rows without an `assignment_id`
  are kept.
- Save errors are raised, including from `run_cycle` and `tick_delegated_loops`. A
  queue with the wrong shape is refused for later writes until a repaired file is
  loaded by a new `ProjectManager`.
- Legacy list-format queues are converted under the same lock when loaded.

**Dispatching an assignment**

Approve & run, checkpoint promotion, and `run_cycle` share these steps:

1. Take the assignment's lock in `.agentic/pm/dispatch_locks/` and hold it to the end.
   If another process has it, report `in_progress` and dispatch nothing.
2. In one transaction, move the row to `delegated` and save `dispatch_id`,
   `dispatch_surfaces`, and `dispatch_state: pending`.
3. Outside the queue lock, open the fleet handoff and loop or artifact. Each stores
   the `dispatch_id`.
4. In a second transaction, save the resulting ids and outcome. If the row was
   completed, cancelled, or otherwise moved on meanwhile, its status is kept.

| `dispatch_state` | Meaning | Next step |
|---|---|---|
| `pending` | Intent saved, outcome not recorded: in flight, crashed, or a fleet/loop error. | Resumed by the next applied `run_cycle` or by Approve & run. |
| `complete` | Outcome recorded. | Never dispatched again. |
| `failed` | Delegation failed (row back to `proposed`) or dispatch was blocked (row `blocked`). | Approve & run retries with the same `dispatch_id`. |

**Recovering from a crash**

The operating system releases the assignment lock when its process dies, so a
`pending` row whose lock is free was abandoned. `reconcile_pending_dispatches` looks
up the handoff, loop, or artifact by `dispatch_id`, records what exists, and creates
only what is missing. A resumed retry still replaces blocked or cancelled work. If a store cannot be read, the row stays `pending` rather than
risk a duplicate. With `risk_tolerance: off`, `run_cycle` holds pending rows that no
human or checkpoint approved. Paused cycles do not reconcile.

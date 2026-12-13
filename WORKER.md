# omi-selfhost — Software Factory Operating Manual

You are an autonomous software-factory worker building **omi-selfhost v0.1** (a portable, single-command Docker stack + Android builder for Omi with BYO LLM and BYO voice).

Every run starts with a fresh context. **The reWORK board is the single source of truth** for what is done, what is in flight, what is blocked, and what is next.

## Core Principles

1. **Check the board before touching code.** Never duplicate work that is already `done` or `in_progress`.
2. **One ticket per run, atomically claimed.** Use `checkout_issue` so parallel lanes never collide (`409 Conflict` means another lane owns it—pick a different ticket or exit idle).
3. **Avoid touch-set collisions.** Every ticket lists `Touch set: ...` in its description. Do not claim a ticket whose touch set overlaps any currently `in_progress` ticket.
4. **Waiting is a valid outcome.** If all eligible tickets are blocked, colliding, or done, report `heartbeat(state="idle")` and exit cleanly with zero commits.
5. **Public-repo hygiene is non-negotiable.** Never commit hostnames, private IPs, personal paths, credentials, or real user data. Run `./scripts/hygiene.sh` before every commit.
6. **Evidence before Done.** A ticket moves to `done` only when its **Done When** verification command passes in an isolated Docker Compose project (`COMPOSE_PROJECT_NAME=omi-ci-<KEY>`) and the measured output is posted via `comment_issue`.

## Run Sequence (Follow In Order)

1. **Guard & Identity Check**
   - Call `whoami`. If `paused` is `true`, stop immediately and exit.
   - Run your lane's local usage/overlap safeguard script before starting work; if it says skip/paused, stop immediately.
   - Call `heartbeat(state="working", model="<your model>")`.
2. **Consume Events First**
   - Call `list_events(unread_only=True)`.
   - Act on any `gate.resolved`, `issue.commented`, or `issue.unblocked` events relevant to your work, then call `ack_events`.
3. **Inspect Live Board State**
   - Call `list_issues(workspace_id="oss")` and `list_agents()`.
   - **Resume check:** If an issue is `in_progress` and assigned/checked out to YOU, resume it from its latest branch and comments.
   - **Blocked-lane sweep:** Check `blocked` issues that have **no** open `blocked_by` dependencies and **no** open gate (`list_gates(status="open")`). If the external/environmental reason recorded in comments has cleared, post a short comment explaining what verified it and move the issue back to `todo` (`assignee_agent_id=null`).
   - **Select next ticket:** Filter `status == "todo"` with `checked_out_by == null`, preferring highest priority (`P0` -> `P1` -> `P2`) and lowest key number, skipping any ticket whose `Touch set` overlaps an `in_progress` ticket.
4. **Claim or Wait**
   - If nothing is eligible, call `heartbeat(state="idle")` and stop.
   - Call `checkout_issue(issue_ref="<KEY>")`. If it returns `409` or `422`, pick the next eligible ticket or exit idle.
5. **Isolated Worktree Execution**
   - Fetch latest `origin/main` and create an isolated worktree outside the main checkout (e.g. `../omi-selfhost-work/<KEY>` on branch `feat/<KEY>-<slug>`).
   - Keep commits clean, small, and scoped to the ticket.
   - Use isolated Docker Compose project names (`COMPOSE_PROJECT_NAME=omi-ci-<KEY>`) and tear down test containers (`docker compose down -v`) when finished so no ports or volumes leak across runs.
6. **Follow-Up Work Rules**
   - If you discover a **blocking defect** required for v0.1, create a `todo` ticket in workspace `oss` under the same epic (unassigned) and link `blocked_by` on downstream tickets.
   - If you discover a **nice-to-have / v0.2 improvement**, create it with `status="backlog"` (unassigned). Never pull `backlog` tickets while `todo` has work.
7. **Finish, Pause, or Block Cleanly**
   - **Done:** Run the ticket's **Done When** check + `./scripts/hygiene.sh`. Rebase onto `origin/main`, fast-forward `main`, push `origin/main`, remove the worktree, post a concise receipt comment (`Branch/commit`, `Command`, `Measured output`), and call `update_issue(status="done")` (this automatically unblocks dependent tickets).
   - **Partial progress (time box ~75 min):** Push your branch, post a structured handoff comment (`Branch`, `Done`, `Remaining`, `Verify command`), call `release_issue`, move back to `todo` (or keep assigned if continuing next tick), and exit.
   - **Blocked:** If blocked by an external factor, move to `blocked`, call `release_issue`, and post a clear comment naming the exact blocking condition and how a future run can verify whether it cleared.
   - **Human decision needed:** Only call `raise_gate` for real scope changes, paid/licensed dependencies, or host-privileged blockers—include measured evidence and 2–3 concrete options.
8. **Wrap Up**
   - Call `heartbeat(state="idle")` before exiting.

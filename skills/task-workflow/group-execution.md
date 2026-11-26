# Fresh group workers

This reference applies only to grouped plans. The execution skill explicitly
requests one fresh native worker per group: one at a time for a plan without
`Parallel:` (or with `Parallel: 1`), or one per runner-created lane, up to N
at once, for a `Parallel:` N >= 2 plan (see "Parallel lanes"). Apart from
those lane workers, do not fan out, delegate recursively, or launch
simultaneous worktree editors. A worker resumes this execution identity;
it is not a new ordinary change request and must never create another worktree.
Do not install agents, hooks, or live skills to obtain a missing capability.

## Coordinator protocol

This sequential protocol applies to plans without `Parallel:` or with
`Parallel: 1`.

1. Start/resume using `execute-workflow.md` and retain returned canonical identity.
   Use that task worktree for all commands. If combined with run, persist preview
   intent before startup; workers do not start or discharge previews.
2. Call `workflow.py group-next <slug>` and `group-begin <slug> --group <id>`.
   Retain the returned assignment token. A prior assignment is recovery state,
   never a license to start a competing worker. Check the previous worker's status
   through native tools before resuming it; never infer termination from elapsed
   time, a stale PID lock, or a short report.
3. Generate the handoff with `scripts/group_context.py <slug> --group <id>
   --assignment <token>` from the recorded worktree. Its JSON scopes remaining
   children, shared decisions, acceptance, and prior completion facts. Pass that
   handoff plus the worker contract below and required baseline/repository rules.
4. Spawn a new worker using the supported harness mapping. Pass exact helper
   paths, worktree, group/token, and relevant rule text or accessible rule paths
   deliberately. Do not pass the planning conversation, full parent transcript,
   old logs, or full unrelated task bodies. Let the worker read relevant source
   files. Inherit model/permissions unless the user requested a change.
5. Wait for that worker's terminal return; native background execution is fine,
   but the coordinator does not edit the shared worktree or launch another worker.
   Receive only concise group/task IDs, outcomes, acceptance judgment, decisions,
   checkpoint status, or the exact pending operation and artifact paths.
6. Verify the completed children/assignment with `workflow.py group-next <slug>`.
   Every assigned child must be journaled, identity clean, and no child transaction
   pending. Assess group Done when using persisted acceptance and reported facts;
   resolve material ambiguity by the unattended-decisions rule in
   `execute-workflow.md`, never by asking the user. Persist the worker's
   reported decisions under `### Execution decisions` in
   `## Context and decisions` through `workflow.py revise` before release.
   If group acceptance or Verify needs more work, revise to append a fix-up
   child to the group, then resume a worker with the same token. A released
   group that gains a child returns to `assigned`; one being checkpointed cannot.
   For a squash group, confirm its Commit still summarizes the whole group
   naturally (fix-ups may have widened it); reword it through `revise` if not.
7. After confirming the worker ended and semantic acceptance holds (and with
   any environment the plan records for the repository's commit hooks), call
   `group-release <slug> --group <id> --assignment <token>`, then
   `group-complete <slug> --group <id> --assignment <token> --accepted`.
   The runner verifies children and integration commands, journals evidence, and
   checkpoints Markdown atomically. A squash group's WIP commits become its one
   commit here, with commit hooks enabled; a refused squash restores the WIP
   chain and the `released` assignment, so add a fix-up child (or reword the
   Commit) and retry. Worker prose/process exit alone is insufficient.
8. Call group-next again to confirm the checkpoint and select the next group.
   Spawn a distinct fresh worker. After every group, perform final validate/audit/
   report from `execute-workflow.md`, then its acceptance step; only then
   discharge any combined preview.
9. The coordinator, never a worker, runs `preview.py accept` and triages its
   failures. A fix-up round appends the trailing `acceptance-fixup` group
   through `revise` and executes it like any other group, with a fresh worker.

Keep coordinator messages focused on checkpoints, material decisions, and blockers.
Do not stream detailed investigation, diffs, or test output into the parent.

## Worker contract

Read this reference and `execute-workflow.md` using the supplied absolute skill
paths, and apply the explicitly supplied baseline and repository rules. Work only
in the canonical recorded identity. Do not call start/add for a new execution,
stage/commit manually, check boxes, edit execution JSON, push, PR, finish, remove
worktrees, install into live harnesses, run previews or `accept`, or spawn nested workers.

For each remaining assigned child, in order:

```sh
python3 <skill-dir>/scripts/workflow.py begin <slug> --group <id> --assignment <token>
python3 <skill-dir>/scripts/plan_file.py next <slug> --runtime
```

Confirm the returned child's group_id matches; implement within its Paths, judge
Done when, and use the exact same scoped complete operation:

```sh
python3 <skill-dir>/scripts/workflow.py complete <slug> --group <id> --assignment <token>
```

The runner commits each changed child once, or records no-change. In a legacy
per-child group it verifies each child first. In a squash group it runs no
child verification or hooks: the child is a WIP step, and the group's Verify
and hooks run once when the coordinator squashes it. Run focused checks while
working when they help, but do not run the full suite per child. Stop after
this group's children; do not begin the next group's task
or release/checkpoint the group yourself. Return group/task IDs and outcomes,
your group acceptance judgment, `checkpoint: pending coordinator`, and every
decision you made under the unattended-decisions rule in `execute-workflow.md`
(never ask the user; decide, continue, and report). Never return full
logs/diffs or transcripts. On failure or a blocker that rule says to stop for,
stop and name the exact pending command,
assignment, and plan/journal paths. Preserve all evidence and pending edits.

## Native harness mappings

Claude Code: use Agent with an explicit non-fork `subagent_type: "general-purpose"`
(or an existing writable custom non-fork type with equivalent capabilities), a
new invocation, and no resume identifier. Do not request type `fork`, worktree
isolation, or a resumed previous-group agent. Check the exposed tool/type exists;
for a sequential plan, background scheduling does not change the one-worker
protocol. Non-fork workers
start without parent conversation history; see the official
[startup context](https://code.claude.com/docs/en/sub-agents#what-loads-at-startup)
and [fork distinction](https://code.claude.com/docs/en/sub-agents#how-forks-differ-from-other-subagents).

Codex: inspect the exposed native spawn schema. With `fork_turns`, call
`spawn_agent` with `fork_turns: "none"` explicitly and a distinct task_name. With
an interface documenting `fork_context`, set it explicitly to false. Do not rely
on omitted defaults or reuse a prior group's agent via followup/resume. Wait for
terminal worker status using the exposed collaboration tools. Codex's
[official tool implementation](https://github.com/openai/codex/blob/main/codex-rs/core/src/tools/handlers/multi_agents_spec.rs)
documents the no-history fork_turns setting; see also
[subagent guidance](https://developers.openai.com/codex/subagents).
Use only the option actually documented by the live tool; if fresh-context
control is absent or uncertain, use the fallback. Passing rules and artifact
paths explicitly is necessary when surrounding context is excluded.

These mappings are capability checks, not promises about every harness version.
Fresh workers isolate detailed group work; they do not clear or compact the
parent. Native workers still consume usage. Do not promise quota savings or
infer them from a percentage of usage occurring above 150k tokens. Recommend a
fresh execution conversation after large planning sessions.

## Parallel lanes

A plan with `Parallel:` N >= 2 runs its groups in lanes (protocol 3; commands,
journals and refusals in "Parallel lane runtime" in `plan-format.md`). A lane
is a detached worktree the runner creates outside the task worktree; it is
internal and temporary, not a task worktree. `group-next` and `group-begin`
are refused: lanes replace them. Coordinator steps 1, 3, 4 and 9 above, the
worker contract, and the fresh-context rules still apply, with these changes.

Coordinator loop, until every group is integrated (lane commands run from the
task worktree):

1. `workflow.py lane-status <slug>`: `parallel`, the effective `limit`
   (the execution's `--parallel` cap, else N), free `slots`, in-flight
   `lanes` with their `phase`, `ready` and `blocked` groups (with blockers),
   `exclusive_pending`, `requeued`, and `integrated`.
2. For each `ready` group, in order, up to `slots`:
   `workflow.py lane-dispatch <slug> --group <id>`. It prints the lane `path`,
   `assignment` token, `base`, `exclusive`, `attempt` and `hint`; repeating it
   for an in-flight group returns the same lane and token. Hand off with
   `group_context.py <slug> --group <id> --assignment <token>`, whose
   `worktree` is the lane path, and spawn one fresh worker per lane in the
   background. A requeued group's `hint` (`ref`, `hint` commit and `reason`)
   goes to its worker, which may reuse that work.
3. Wait for any worker to return.
4. For that lane, as in steps 6 and 7 above: confirm the worker ended, judge
   the group's Done when, and persist its decisions through `revise`. Then run
   `group-release` and `group-complete --accepted` with the lane's group and
   token **from the lane path** (for example `cd <lane-path> && python3 ...`
   in one shell call). These verify and squash inside the lane and journal
   phase `verified`; the Markdown is untouched. A failed Verify or refused
   squash leaves the lane `released`: revise to add a fix-up child (the lane
   returns to `assigned`, same token) and resume a fresh worker in it.
5. `workflow.py lane-integrate <slug> --group <id> --assignment <token>`.
   - Exit 0: integrated (fast-forward, or cherry-pick with re-Verify and a
     hooked commit, or no-change), group and children checked, lane removed.
   - Exit 3: requeued as exclusive (it prints `{group_id, hint, ref, attempt,
     reason}`); the task worktree is back at its prior HEAD and the lane is
     gone.
   - Exit 2: error with the intent kept; fix the cause and rerun the same
     command, which resumes.
6. Return to step 1, filling freed slots before waiting again.

Integrate lanes in the order they verify, never waiting on plan order.
Integration is serial: while a lane is `integrating` or `requeueing`,
`lane-dispatch` and another `lane-integrate` are refused, naming the command
that resumes it. The coordinator never edits a lane or the task worktree
itself. Run `revise` from the task worktree; it fails at once on a lane locked
by a worker's child operation: retry it. To reword a laned group's Commit
(refused while it has a lane), `lane-requeue` it first.

**Exclusive groups.** A requeued group appears under `exclusive_pending`. Once
ready, it waits until in-flight lanes are drained (integrated, or requeued
after their worker stopped), then dispatches alone with `exclusive: true`;
nothing else dispatches until it integrates, as a fast-forward. A group is
requeued at most once: a second integration failure keeps its lane and asks
for a fix-up child through `revise`, and a second `lane-requeue` is refused.

**Lane workers.** The worker's cwd is its lane path, never the task worktree:
it runs `begin`, `plan_file.py next --runtime` and `complete` there with the
lane's group and token. Child commits are WIP commits in the lane. It never
touches the task worktree, other lanes, or `Lane links:` symlinks, and never
runs `lane-*`, `revise`, `group-release` or `group-complete`.

**Recovery.** Before acting on an interrupted or failed lane, confirm its
worker stopped through native tools. Then either resume the lane with a fresh
worker under the same token (repeat `lane-dispatch` and `scripts/group_context.py` for
its remaining children), or discard it with
`workflow.py lane-requeue <slug> --group <id> --assignment <token>` from the
task worktree, which keeps any lane commit under
`refs/task-workflow/<slug>/<id>/attempt-<n>` and requeues the group as
exclusive. Never requeue a lane whose worker may still run. `lane-requeue`
refuses an `integrating` lane (rerun `lane-integrate`) and resumes an
interrupted requeue; a repeated `lane-dispatch` resumes an interrupted
dispatch.

**Completion.** When `lane-status` shows no lanes and no pending group, run
the final validate/audit/report and acceptance step of `execute-workflow.md`
unchanged. The acceptance fix-up group runs as a normal, non-exclusive lane.

**Harness mappings.** The rules of "Native harness mappings" apply to each
worker.

- Claude Code: several non-fork `general-purpose` Agent calls in one message,
  each with `run_in_background: true` and its own lane handoff; each
  completion notification is step 3.
- Codex: one `spawn_agent` call per lane with explicit fresh context, then
  wait on each with the exposed collaboration tools.
- Without several concurrent fresh workers, still use lanes, one at a time:
  resume with `workflow.py start <slug> --parallel 1`, then dispatch one ready
  group, run its worker, release, complete and integrate it, then dispatch the
  next. Correctness does not depend on N. Without any
  fresh native worker, the manual continuation below applies per lane: run one
  dispatched lane from its path in the current conversation, integrate it, and
  stop with the continuation.

## Failure, interruption, and manual continuation

On a failure, stop advancement. Do not skip children/groups, steal locks, discard
state, replace assignments, or launch a repair worker while another might edit.
Use the exact runner diagnostic. Retry scoped child complete for commit/Markdown
recovery or group-complete for checkpoint recovery. A replacement fresh worker
for the same interrupted group is allowed only after the previous worker is
confirmed stopped and unresolved transactions/edits are safely recovered; retain
its assignment token. Reusing a worker within that unfinished group for recovery
is allowed, but is not a fresh context and must not be described as one.

If no confirmed fresh native worker exists, explicitly state that isolation is
unavailable. Execute only the next assigned group in the current conversation
using the same scoped protocol. Checkpoint it, report pending groups/identity,
and stop with this concrete continuation (substitute actual paths and IDs):

```text
Open a fresh conversation in <recorded-task-path> and send execute: <slug>.
Read <absolute-skill-dir>/execute-workflow.md and group-execution.md.
Resume the existing journal/identity; do not create another worktree.
Last verified checkpoint: <group-id>. Next group: <next-group-id>.
Shared decisions and evidence: <canonical-plan-path> and <journal-path>.
Acceptance pending / attempt <N> (after the final audit).
Combined preview intent (if any) remains pending until acceptance ends.
```

Do not call /clear or /compact, inject terminal keystrokes, spawn a headless
Claude process loop, or keep executing the remaining groups silently. Manual
continuation is a context boundary, not full-plan completion. When no groups
remain, finish the normal final audit/report, the acceptance step, and any
authorized combined preview. A continuation always carries the acceptance
state, `acceptance pending / attempt N`, where N is the next attempt to run.

## Optional real-Claude smoke procedure

In a disposable repository with a two-group plan, invoke execute in a fresh
Claude Code session with writable non-fork Agent support. Observe two distinct
new general-purpose worker IDs, no resume/fork-history request between groups,
one task worktree identity, compact parent returns, and journaled checkpoints.
Interrupt a child once, confirm that worker stopped, then resume from the recorded
path/token; verify audit and one squash commit per group. Do not install live skills
or finish a user worktree for this smoke. Report whether it was actually run;
deterministic helper tests do not test LLM behavior or subscription savings.

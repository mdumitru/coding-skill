# `execute:` Mode

The text after the exact keyword is a lowercase kebab-case plan slug, without
an extension or directory, optionally followed by `parallel: <K>` (K from 1 to
8): pass it to start as `--parallel <K>`. Read `plan-format.md` for grammar and recovery.
Resolve helpers by absolute path within this skill, retaining that path after
changing directories. Never search for a fallback plan or derive task paths.

## Start or resume

From the target repository, run:

```sh
python3 <task-workflow-dir>/scripts/workflow.py start <slug>
```

The runner validates executable metadata and locks the canonical external plan.
Before starting a new run, it fetches every configured remote and fast-forwards
the target branch if needed. In a faur workspace it refreshes the launch branch
before creating a task worktree, or the explicitly authorized `--existing`
worktree when reusing one. A fetch failure, unresolved upstream, or diverged
branch stops startup. A repository with zero configured remotes uses local HEAD.

Faur owns task identity and strict unique creation. Startup updates the plan's
Worktree/Launch fields atomically using faur's response. Plain repositories work
in place. Use the returned path for all subsequent work. Before editing, check
the plan's acceptance conditions against the refreshed checkout. Use the
runner's verified no-change outcome for work upstream has already completed.

`--parallel <K>` caps this execution's lanes in flight at K instead of a
`Parallel:` plan's N, for example lower on a small machine or `1` to run one
lane at a time. It is journaled, so a resume keeps it unless given again, and
is refused for a plan without `Parallel:` N >= 2.

For an existing run, call start from its recorded task path. The runner resumes
its recorded history and pending transactions. Interrupted startup may require
its recorded origin as described in the diagnostic.

An old faur version is a blocker: relay the diagnostic. When explicitly using
a companion project, supply `--faur-argv` as a JSON executable argv prefix;
it is recorded for all later calls. Use `--existing <name>` only when the user
explicitly authorized that existing worktree, or when adopting this same task's
already-created worktree during an authorized workflow migration. Never infer
reuse from launch location. Legacy plans can be migrated with
`scripts/plan_file.py init <slug> --migrate`; add the missing executable content
before startup and validate with `--runtime`. Checked legacy tasks require
real commit Outcomes and matching verification Evidence for adoption.

## Unattended decisions

Execution runs while the user is away; a question waits for hours. Never ask
the user a question (no AskUserQuestion or equivalent) during execution.
Settle ambiguity from `## Context and decisions` first, especially its
`### Resolved questions`. Otherwise choose what the plan, repository
conventions, and the most reversible path recommend, record it under
`### Execution decisions` in `## Context and decisions` (decision and one-line
reason) through `workflow.py revise`, and continue. Stop, preserving the exact
pending state, only when no choice is safe: an irreversible or outward-facing
action the plan does not authorize, a missing credential or external resource,
or a contradiction with a recorded decision. The final report lists every
execution decision so the user can review it.

## Grouped execution

For plans with Group IDs, read `group-execution.md` completely. This skill
explicitly requests delegation: automatically create one new worker with no
conversation-history inheritance for each coherent group when the harness
supports it. Without `Parallel:` (or with `Parallel: 1`) workers run one at a
time, as follows. Pass scoped persisted context and required rules, use the
one recorded worktree, wait for worker return, then verify and journal its group
checkpoint before advancing. Keep investigation, diffs, and test logs in the
worker/artifacts. Never reuse a completed group's worker for the next group.
The coordinator owns final audit/report, acceptance, and preview intent. A failed or ambiguous
operation stops advancement and preserves the exact assignment and journal.

If the harness cannot create a confirmed fresh native worker, follow the
one-group/manual fresh-session fallback in that reference. Never silently run
all remaining groups in the current conversation or claim automatic isolation.
For an existing assignment, resume only after confirming its previous worker
has stopped; use the same group/token and recover pending transactions first.

A plan with `Parallel:` N >= 2 instead follows "Parallel lanes" in
`group-execution.md`: the coordinator dispatches ready groups into
runner-created lanes, one fresh background worker per lane up to N (or the
execution's `--parallel` limit), and
integrates each verified lane into the one task worktree. Lanes are internal
and temporary, never task worktrees; the final checks below are unchanged.

## Flat execution: one task at a time

```sh
python3 <task-workflow-dir>/scripts/workflow.py begin <slug>
python3 <task-workflow-dir>/scripts/plan_file.py next <slug> --runtime
```

Begin chooses the next task in order, checks the clean recorded identity, and
journals start HEAD. Implement that task within its allowed Paths. Evaluate
its Done when condition semantically. Ambiguity follows the unattended rule
below: record the decision in scratch Markdown and call
`workflow.py revise <slug> --content <scratch-file>` before continuing. Revisions
preserve stable IDs/order, identity, checked state, and completed evidence; they
may add new pending tasks after every completed or active task.
Do not bypass drift checks or discard diagnostic state.

After semantic acceptance, run:

```sh
python3 <task-workflow-dir>/scripts/workflow.py complete <slug>
```

The helper checks paths/message policy, executes Verify argv arrays without a
shell, detects verification mutations and partial staging, stages only allowed
changes, commits once, and writes progress with evidence. Squash-group children
skip verification and hooks; their group verifies and commits once (see
`plan-format.md`). It handles verified
no-change outcomes. Do not pre-mark checkboxes, stage the plan, or manually
commit runner-managed tasks. On a failure, preserve pending state and relay
its diagnostic. Retry complete to reconcile a journaled matching commit after
an interruption; never reset state to manufacture a clean run.

## Combined `run:` requests

When the same request also contains `run:` (bare or naming this slug), read
`run-workflow.md`, record the preview intent with `preview.py intent
--execute-slug <slug>` before start, and keep it through retries. Only after
the final audit and acceptance below, discharge it and report the preview URLs:
a `passed` acceptance already did; after `not-declared` or a final `failed` or
`error` result, start the preview with `preview.py run --execute-slug <slug>`.
A conflicting run slug or several execute slugs stop the request before any
work.

## Final checks and report

After all tasks and (for grouped plans) every verified group checkpoint, run:

```sh
python3 <task-workflow-dir>/scripts/plan_file.py validate <slug> --runtime
python3 <task-workflow-dir>/scripts/workflow.py audit <slug>
python3 <task-workflow-dir>/scripts/workflow.py report <slug> --markdown
```

Run any additional final repository checks required by the plan. Audit requires
successful ordered evidence, intact commit ancestry, clean matching identity,
every required group checkpoint, and no unresolved transaction. After the
audit passes, run the acceptance step below, then report the canonical path,
branch, and actual commits from recorded facts. Stop without pushing, integrating, or removing
the task. Only a later exact `finish`, `finish in <branch>`, `finish <task>`, or
`finish <task> in <branch>` (from any session) authorizes finish;
a PR still requires a separate explicit request, and a PR of the unfinished
task worktree removes it afterwards through the `worktree-workflow` skill. Do not install into live
harnesses as part of verification.

### Acceptance

After every audited execution, always run, from the task worktree:

```sh
python3 <task-workflow-dir>/scripts/preview.py accept --execute-slug <slug>
```

It can take hours. In Claude Code, run it as a background command and wait for
its completion notification; never poll it, and never run it in the
foreground, where the shell timeout would cut it off. Read `run-workflow.md`
("Acceptance") for the protocol. Act on its `acceptance` outcome:

- `not-declared`: nothing more.
- `passed`: report the preview URLs and the report path.
- `error`: no fix-up. Report its diagnostic prominently and leave the preview
  up.
- `failed` on attempt 1: run the single fix-up round below.

The fix-up round:

1. Triage every failure from the returned `failures` and the report files as
   **attributable** to this plan's diff, or **unrelated** (already failing on
   the destination branch, a flaky timing failure, or an external service).
2. Record the triage (each failure, its verdict, and why) under
   `### Acceptance triage` in `## Context and decisions`. When nothing is
   attributable, record it through `workflow.py revise` and report without a
   fix-up.
3. Otherwise, in the same revision, append one trailing group,
   `acceptance-fixup`: a squash group whose Commit follows the repository's
   commit policy (in a legacy per-child plan, its children carry the Commits),
   whose Verify reuses the plan's relevant integration checks, and with one
   child per independent fix. A flat plan appends trailing tasks instead.
4. Execute it as any other group (a fresh worker for grouped plans), then
   validate, audit, and run `accept --execute-slug <slug>` again: attempt 2,
   which restarts the preview because HEAD moved.
5. Report attempt 2's result, whatever it is. Never start a third attempt or
   a second fix-up round; only an explicit user request authorizes `--rerun`.

A final `failed` or `error` result needs the user's attention: warn about it
prominently with the summary, the failures, and the report path. It never
blocks `finish`.

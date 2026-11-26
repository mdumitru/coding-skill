# `plan:` Mode

Before investigating, refresh the target worktree:

```sh
python3 <task-workflow-dir>/scripts/workflow.py sync
```

This fetches every configured remote and fast-forwards the current branch if
needed. Stop and report a sync failure. Check the refreshed checkout against
the request before writing a plan. If upstream already resolved it, report
the relevant evidence and skip creating a plan.

Read `plan-format.md` and investigate enough for another agent to execute the
content. After the refresh, planning writes only the external readable plan.

Choose the user's lowercase kebab-case slug or a short descriptive one, at
most 63 characters. Resolve
the canonical location from the target repository:

```sh
python3 <task-workflow-dir>/scripts/plan_file.py resolve <slug> --create-parent --json
```

## Resolve every question now

Execution runs unattended and never asks the user anything (see
`execute-workflow.md`), so planning is the only time to ask. After
investigating, list every decision execution could otherwise stall on:
ambiguous requirements, design, API, naming, or dependency choices, scope
boundaries, edge-case behavior, missing credentials or services needed for
verification, and any destructive or outward-facing step. Settle what the
repository and its conventions already answer yourself; ask the user the rest
in as few question batches as possible (Claude Code's AskUserQuestion takes up
to four per call), each with the recommended option listed first. When a batch
comes back without answers (the user is away, or the harness's question
timeout fired), take the recommended option for every unanswered question.
Record each one under `### Resolved questions` in `## Context and decisions`
as question, answer, and source (`user` or `default`), so the executor reads
the outcome rather than re-asking. Do not create the plan while a known
question is open.

## Write the plan

Prepare UTF-8 Markdown content in a scratch file outside the repository. Include
a `# TODO:` title, one `## Context and decisions` section, one top-level
Worktree slug for faur layouts, and ordered top-level unchecked groups. Do not
record launch identity yourself; startup consumes faur's returned identity.
Group changes that share investigation, files, dependencies, or decisions into
coherent execution units. Avoid arbitrary tiny groups and one oversized group.
Each group must stand on its persisted context without the planning conversation:
record its purpose, relevant interfaces/findings, a stable Group ID, a Commit
subject, meaningful Done when acceptance, and at least one integration Verify
argv. Group metadata uses two spaces and precedes the children.

Every new group is a squash group: it lands as exactly one commit, and its
Verify (linters, type checks, tests) runs once, at that commit. Choose checks
that prove the children work together. The squash commit also runs the
repository's commit hooks (read its pre-commit configuration) over every file
the group changed, so never repeat a hook's check in Verify: where hooks lint
and type-check, Verify runs only what they skip, typically the tests, and
never a helper mode that reruns the hooks' type checker. Record any
environment the hooks need (for example a variable from repository
instructions) in `## Context and decisions` so `group-complete` receives it. The group Commit is one natural,
imperative summary of the whole group, never the child descriptions joined
together; it carries no Body unless the user explicitly asked for commit
bodies. In a faur organization repository it is `<type>(<scope>): <summary>`
with a one-line `Body:` explaining why (it may list the child changes and
finding IDs); use the dominant scope when the group spans several components,
and a `feat` or `fix` group includes its tests (see `plan-format.md`).

Size groups by shared context and verification cost, never by the commit count
you want: coarser history is accepted. Children are work steps, not commits.
Do not split work into one-child groups to keep commits small; split only
unrelated work or work that needs separate investigation.

Inside each group, indent child steps two spaces and their metadata four
spaces. Every child needs a stable Task ID, explicit JSON Paths patterns, and a
subordinate Done when condition, and never Commit, Body, or Verify: children
commit as unverified WIP steps that the group squashes. Keep the objective, settled decisions, cross-group constraints,
and durable handoffs in `## Context and decisions`. Workers read relevant files
themselves; do not rely on chat history or include investigation/test transcripts.
Use the exact grouped example in `plan-format.md`. Never include TODO/plan
artifacts in commit paths. Flat executable plans remain supported; do not
silently regroup an existing or in-progress plan.

Create and validate without overwriting existing plans:

```sh
python3 <task-workflow-dir>/scripts/plan_file.py init <slug> --content <scratch-file>
python3 <task-workflow-dir>/scripts/plan_file.py validate <slug> --runtime
```

Init supplies IDs for legacy content lacking them, preserves prose, and refuses
an existing destination. Report the canonical path returned by the helper.
Structural validate remains available for old readable plans, but execute
requires the documented executable metadata. Planning never installs tools or
skills, pushes, opens a PR, or integrates/removes a worktree.

## Parallel groups

A squash plan may run independent groups at the same time in lanes (see
"Parallel plans" in `plan-format.md`). The schedule trusts the declared
`Paths`, so declare each child's completely, including tests, fixtures and
docs it edits; an omitted path lets two lanes collide at integration. After
`init` and `validate`, inspect the schedule:

```sh
python3 <task-workflow-dir>/scripts/plan_file.py schedule <slug>
```

- `Parallel: N`: opt in when the schedule shows more than one group per
  round on average (pending groups divided by the number of `rounds`), and set
  N to its `suggested_parallel`: the widest round, capped by half this
  machine's CPUs (every lane runs the project's Verify) and 8. A suggestion of
  1 means stay sequential. Another N needs a reason. The plan's N is a
  default: `execute: <slug> parallel: <K>` caps one execution differently.
  Without `Parallel:`, or with `Parallel: 1`, execution stays sequential, and
  an execution cannot switch modes later, so decide before `execute:` starts.
- `Merge json:`: list the append-only shared JSON catalogs many groups add
  keys to (translation catalogs, registries). `hot_paths.conflicting` shows
  which shared patterns serialize groups; only key-additive JSON belongs here.
- `Lane links:`: list the untracked dependencies lanes need, such as
  `node_modules` or `.venv`. Each must exist in the task worktree and be
  Git-ignored by a pattern without a trailing slash.
- `After:`: when several groups need the same shared helper, move that change
  into an early foundation group and name it in each dependent group's
  `After:`. Use `After:` for dependencies the Paths do not show.

Adjust the created plan for these fields only before `execute:` starts, then
validate and inspect the schedule again.

Recommend starting `execute: <slug>` in a fresh conversation after a large
planning session. Native workers isolate each group's detailed work; they do
not clear the parent session or guarantee subscription savings. If fresh native
workers are unavailable, execution checkpoints one group and returns explicit
fresh-session continuation instructions (see `group-execution.md`).

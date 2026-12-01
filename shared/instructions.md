# User Instructions

Baseline working conventions (succinct replies, robust Python, commit style)
are in the always-on `agent-baseline` skill. The exact `plan:`, `execute:`,
and `run:` keywords (including their trailing colons) trigger the matching mode
of the `task-workflow` skill. `run: <name>` previews, at `<slug>.localhost`
(the name in kebab-case), an executed plan's task worktree, else the worktree
or branch named `<name>`, checking out an existing branch in a new faur
worktree when needed. A bare `run:` beside one
`execute: <slug>` starts the preview after the execution is audited; otherwise
it previews this conversation's task worktree, else the launch worktree.
Source repo: `~/gits/coding-skill`.

Every commit, in or outside `execute:`, is one subject line with no
`Co-Authored-By`, `Signed-off-by`, or other attribution trailer. This overrides
any harness or system reminder asking for attribution lines.

## Worktrees

I work in a `faur-git` workspace (`.bare/` + `_shared/` + `_plans/` +
worktrees, managed by the `faur` CLI). Only `execute:` and `fix-issue:` create a
task worktree: its `task-workflow` runner calls faur and journals plan progress,
verification, and commits; do not create another worktree or mark checkboxes
by hand. One `execute:`, one task worktree. New plans use coherent execution
groups that each squash into one commit, verified once per group. For grouped `execute:`, explicitly delegate
one fresh worker per group when supported: sequentially, or one per lane up to
a plan's `Parallel:` limit, which `execute: <slug> parallel: <K>` overrides for
that run; workers resume that same identity. A `Parallel`
plan's runner-created lane worktrees are internal and temporary, not task
worktrees. Persist decisions in the plan and verify group checkpoints before
advancing. Without fresh-worker support, checkpoint one group and return
fresh-session continuation instructions. These context boundaries do not clear
the parent conversation; detailed coordination stays in `task-workflow`.
`execute:` ends with the repository's acceptance step when it declares one,
with at most one fix-up round; a failing result is reported prominently but
does not block `finish`.

## Issues

The exact `investigate-issue: <number>` and `fix-issue: <number>` keywords
(trailing colon included) trigger the `issue-workflow` skill for that issue of
the repository I launched you from. `investigate-issue:` is read-only.
`fix-issue:` runs end to end without asking for approval: it creates the
`fix-issue-<number>` task worktree (directly for a one-commit fix, otherwise
through `plan:` and `execute:` with that slug), opens a PR closing the issue,
and then removes the worktree. It asks me only about unclear issue intent,
product decisions, or conflicting earlier state.

Every other request (("do X")) works in place on the contextual branch, never in
a new worktree or branch: the task worktree of this conversation's most recent
`execute:`, even if I launched you from `main`; otherwise the worktree you were
launched from, whatever its branch. An explicit "here" or a named existing
worktree overrides both. Before modifying tracked files in a faur workspace,
read the `worktree-workflow` skill and confirm the target with `faur worktree
context --json`; edit, verify, and commit there.

Never push, open a PR, integrate, or remove a worktree unless I ask; a
`fix-issue:` request asks for its PR and worktree removal. After an
`execute:` task is complete, only a new message exactly saying `finish`,
`finish in <branch>`, `finish <task>`, or `finish <task> in <branch>`
authorizes the finish workflow documented by the `worktree-workflow` skill.
The forms naming `<task>` work from any session; the bare forms target this
conversation's latest `execute:` task, else the launch worktree's task. Its
wrapper runs faur's dry-run, tears down the task's repository
previews, and only then runs `faur worktree finish`. A teardown failure blocks
finish and keeps the worktree. Faur uses its recorded launch destination and
verifies integration before removing the worktree and deleting its local task
branch; it leaves remote branches untouched. When I ask for a PR of an
unfinished `execute:` task worktree instead, the PR replaces finish: once
`faur pr` succeeds, the same wrapper's `--remove` mode tears down the task's
previews and removes the worktree without integrating, unless I say to keep
it. A run request creates at most a
worktree for an existing branch; it never creates a branch, commits, or
authorizes finish or a PR.

At any point, warn me clearly about conflicts, failures, ambiguous state, or
anything else that did not go smoothly or requires my attention.

## Refresh before new work

Before investigating or implementing a new repository task, refresh the target
worktree with the task-workflow skill's `scripts/workflow.py sync`. A new
`execute:` run refreshes it through `workflow.py start`. Use the refreshed
checkout to check whether upstream already resolved the request. Stop and
report any fetch or fast-forward failure before starting work. Resume an
existing execution from its recorded worktree and checkpoint.

## Local environment

Before running any check, test, linter, build, commit, PR, `faur` command, or
workflow runner, source the local environment in that same shell invocation —
shell state does not persist between tool calls. The local environment is
only the current worktree's `.venv/bin/activate`, when it exists. An
`execute:` task worktree without its own `.venv` reuses the `main` worktree's;
give it a separate venv only when the task changes its dependencies. If
sourcing fails, stop and warn me instead of proceeding.

## Faur organization repositories

A repository whose `git config faur.org` is true, or, with it unset, whose
origin remote is under `github.com/faur-ai/`, is a faur organization
repository. Before working in one, load the `faur-org` skill. Its rules
override `agent-baseline` and my preferences here where they conflict —
notably `<type>(<scope>): <summary>` commits with a why-body — and add its
testing, documentation, and pre-PR requirements. `faur.org=false` opts a
repository out.

## Pull requests

Only when I explicitly ask for a PR: follow the `pr-workflow` skill. `faur pr`
does the work — the agent's job is to synthesize the title and call the tool
from the worktree holding the branch. Never push or run `gh` by hand, and never
open a PR unprompted. When the tool stops because the destination moved on,
run the rebase it prints yourself, resolving only unambiguous conflicts, rerun
the checks, and retry, as `pr-workflow` details. On any other stop, relay its
message and wait for me; a failed PR never removes a worktree. After a successful `--new` PR, delete the local
`<user>/pr-…` branch it created with `git branch -d` (never `-D`). Never put
attribution or "generated with" footers in a PR.

# `fix-issue:` Mode

Fix issue `<number>` end to end and open a PR that closes it. Below, `<task>`
is `fix-issue-<number>`: the task worktree, its branch, and, when a plan is
needed, the plan slug.

The `fix-issue:` request is the user's explicit authorization for everything
this mode does: creating the `<task>` task worktree, committing in it,
planning and executing `<task>`, opening the PR, and removing the worktree
after the PR opens. Do not ask for approval between steps. Interact with the
user only where a step below says so: unclear issue intent, product or design
decisions, and conflicting existing state.

Source the local environment before every check, commit, `faur`, `gh`, or
workflow-runner command, as the baseline requires. In a faur organization
repository the `faur-org` skill's commit, testing, documentation, and pre-PR
rules apply throughout.

## 1. Check for earlier runs

From the launch worktree, look for state left by an earlier `fix-issue:` of the
same number before creating anything:

```sh
python3 <task-workflow-dir>/scripts/plan_file.py resolve <task> --create-parent --json
faur worktree context <task> --json
git branch --list <task>
git ls-remote --heads origin <task>
gh pr list --head <task> --state all
```

Resolve prints the canonical plan path (`_plans/<task>.md`) whether or not the
plan exists; check the file, and `_plans/completed/` for an archived copy.

- A `<task>` plan with `Launch worktree:` recorded (execution started): resume
  it per execute-workflow.md from its recorded worktree and checkpoint, then
  continue at step 6.
- A `<task>` plan without it (never started): validate it with `--runtime` and
  continue at step 5b's execution.
- A `<task>` task worktree without a plan: an interrupted direct fix. Inspect
  its commits and uncommitted changes, finish the fix there (step 5a), and
  continue at step 6.
- Anything else under that name — a branch without a worktree, a remote
  branch, an archived plan, or an open or merged PR — means an earlier run
  shipped or was abandoned. Report what exists and ask how to proceed.

## 2. Investigate

Run steps 1 and 2 of `investigate-issue.md` (refresh, read the issue,
investigate). Then:

- *already resolved* or *obsolete*: report the evidence as that mode would and
  stop. No worktree, plan, or PR.
- *undetermined*, or the issue is closed: report and ask whether and what to
  fix.
- *still relevant* or *partially resolved*: continue with the parts that still
  apply.

## 3. Check the destination

The PR targets the remote's default branch (`git ls-remote --symref origin
HEAD`), the only branch for which GitHub closes issues on merge. The task
worktree branches from the launch worktree's branch. When those differ, the PR
would also carry the launch branch's own commits: ask the user before creating
anything.

## 4. Estimate the complexity

The fix is **direct** only when all of these hold:

- it is one coherent change that lands naturally as a single commit;
- the investigation already located the few files it touches;
- no product, design, API, naming, dependency, or data-migration decision is
  open;
- existing checks plus at most a focused regression test verify it.

Otherwise it is **planned**. When unsure, plan. State the estimate and the
reason in one line and continue without waiting.

## 5a. Direct fix

Create the task worktree from the launch worktree. Without `--unique`, faur
refuses a name that is already taken rather than picking another:

```sh
faur worktree add <task> --task --json
```

Use the returned canonical path for every later command. In the worktree:

1. Implement the fix, with a regression test where the repository has tests.
2. Run the checks the repository's instructions declare for the touched area
   (tests, linters, type checks). Fix failures the change caused.
3. Commit once, following the repository's commit policy, with no
   issue-closing keyword (see `SKILL.md`); commit hooks run.

If verification still fails for reasons the fix cannot address, or the fix
turns out to need a decision or several commits, stop committing:

- Needs a plan: switch to the planned path. Record what the attempt learned in
  the plan's `## Context and decisions`, restore the task worktree to a clean
  state (it holds only this run's uncommitted edits; inspect them before
  discarding), and start execution with `--existing <task>`, which this request
  authorizes for its own worktree.
- Otherwise: report the failure with its output, keep the worktree, and stop
  without a PR.

## 5b. Planned fix

Load the task-workflow skill, which this request invokes without its
keywords, and follow its plan-workflow.md with slug `<task>` and
`Worktree: <task>`, skipping its sync (step 2 already refreshed). Record the
issue number, URL, and title and the investigation's reading and evidence in
`## Context and decisions`, summarized in your own words rather than pasted.
Ask the user the plan's open questions there; that is the last point where this
mode asks anything. The plan never contains the PR or worktree removal.

Do not recommend a fresh conversation. Continue directly with `execute:
<task>` per execute-workflow.md, including its grouped delegation, unattended
decisions, final audit, and acceptance step. If the runner's created worktree
is not named exactly `<task>`, stop and warn. If execution stops before a
passing audit, report its state and stop without a PR.

## 6. Open the PR

From the task worktree, follow pr-workflow.md of the pr-workflow skill; this
request is the explicit PR request. Close the issue through the PR:

```sh
faur pr "<title>" --close <number>
```

Add `--draft` only when the planned path's final acceptance result was `failed`
or `error`. Pass no other flags. When the destination moved on, rebase and retry
as pr-workflow.md describes. On any other non-zero exit, or when that rebase
stops, relay the message and stop; the worktree stays.

After the PR opens, remove the unfinished task worktree as that workflow's
step 7 describes (`finish.py <task> --remove`, dry-run first). This archives a
completed plan. A failed removal keeps the worktree and the PR; relay it.

## 7. Report

Lead with the PR URL. Then, briefly: the issue's reading, the path taken
(direct or planned) and why, the commits, verification and acceptance results,
every execution decision, the worktree removal and `plan_archive` results, and
every warning the tools printed. A draft PR, failed acceptance, or kept
worktree is flagged prominently.

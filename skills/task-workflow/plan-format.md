# Markdown plan grammar

A plan has a visible `# TODO: title`, then top-level metadata before its tasks.
Fenced examples do not count. Faur plans have one `Worktree: slug`; optional
`Launch worktree:` (absolute path) and `Launch branch:` must occur together.
Plain repository plans forbid all three fields. The parallel fields
`Parallel:`, `Lane links:` and `Merge json:` are allowed in both layouts (see
"Parallel plans").

Legacy flat tasks are top-level `- [ ] text` or `- [x] text`. Flat plans retain their existing behavior. New plans use execution groups below.
Each task has exactly one subordinate `  - Done when: condition`, before the
next task or heading. Continuation prose is retained verbatim. Executable fields
use the same two-space indentation:

```markdown
# TODO: improve validation

- [ ] Add input validation.
  - Task: validate-input
  - Commit: validate input before processing
  - Paths: ["src/*.py", "tests/test_input.py"]
  - Verify: ["python3", "-m", "unittest", "tests.test_input"]
  - Done when: invalid inputs are rejected by the regression tests.
```

`Task:` is a unique lowercase kebab-case ID. `init --content <file>` supplies
`task-1`, etc. to legacy tasks; `init --migrate` adds IDs in place without losing
prose or checked state. Creation refuses overwrites. Structural `validate`
accepts legacy plans, assigning deterministic IDs in memory. `validate --runtime`
requires explicit Task, Commit, Paths, and at least one Verify per task (a
squash-group child: Task and Paths only) and names missing fields. Only Verify and Evidence may repeat. Paths are repository-relative
patterns; verification is a nonempty JSON argv array, never a shell string.
`Commit:` is a single lowercase-leading subject of at most 80 characters.
Optional one-line `Body:` follows `Commit:`; the runner commits it after a
blank line, wrapped at 72 columns. Faur organization repositories (`git config
faur.org` true, or origin under `github.com/faur-ai/`) require a
`<type>(<scope>): <summary>` subject and a Body; `validate --runtime`, `begin`,
and `complete` refuse pending tasks that do not conform. Elsewhere a Body is
used only when the user explicitly asked for commit bodies.
Imperative wording and semantic acceptance are evaluated by the agent.

`next` returns the first pending typed task as JSON. `complete` delegates to the
workflow transaction: successful evidence and a full commit hash (or verified
`no-change` outcome) are mandatory. Outcome and Evidence fields are written by
the helper. All mutations preserve unrelated text and use atomic replacement.
External runtime records and exclusive per-plan locks live in `_plans/.state/`.
A stale lock must be inspected using its PID; preserve evidence before explicit
removal. Never automatically clear locks or overwrite drifted plans.

`prune` lists, as JSON, completed plans (every task and group checked) whose
task worktree and local branch are both gone, preferring the execution journal's
recorded identity over the `Worktree:` slug. Plans that do not parse, are
locked, have an unfinished journal transaction, or still have preview runtime
state are skipped with a reason. Only `prune --yes` deletes the listed plans
and their journals, re-checking each under its plan lock.

Finishing a task, or removing it after its PR, moves its completed plan and
execution journal into `_plans/completed/` (journals under
`_plans/completed/.state/`); see the worktree-workflow skill. `prune` and plan
commands only look at the top level of `_plans/`, so archived plans are inert
and their slugs are free for new plans.

# Startup and selection

`workflow.py start <slug>` requires an executable plan. Plain repositories work
in place. Faur startup probes `context --json` and a strict task preview before
creation, then calls `add <slug> --task --unique --json`. Version 1 envelopes are
required. Supply `--faur-argv '["/path/to/faur-worktree"]'` to use a companion CLI
without installation; this argv prefix is recorded and must match on retries.
The final JSON includes the returned canonical identity and immutable faur ID.
Run subsequent commands from that task path.

`--existing <name>` is explicit authorization to reuse a named worktree; launch
location alone never implies reuse. Faur validates the requested context.
`begin` selects the first pending task, requires the recorded clean branch/path,
and journals its start HEAD. Repeating the same begin is safe.

Startup journals its boundary before creation and persists the response before
changing Markdown. A retry after response persistence reuses its immutable ID.
If a process dies before the response is durable, startup refuses another add.
Inspect faur's recorded context; `--recover-task-id <id>` explicitly identifies
the interrupted task and verifies its requested slug and launch identity. If
concurrent creation changed the preview name, preserve the journal and inspect
it rather than guessing. Plan drift, stale/corrupt context, wrong branches, and
old faur versions stop with diagnostics; state is retained for inspection.

# Completion, recovery, audit, and reporting

`workflow.py complete <slug>` checks every changed/staged path, refuses partial
staging, and runs each Verify array from the recorded worktree without a shell.
The agent must first judge the Done when condition semantically. Verification
records include argv, exit status, bounded output, and a full-output digest.
Unexpected verification mutations stop completion and remain available for
review. Only allowed changes are staged. Commit intent records start HEAD and
expected tree before Git runs; retries reconcile the one matching commit.
Failed commits retain staging and diagnostics. If a hook reports a correctable
problem, edit only the original task paths and re-run `complete`; the runner
repeats verification, stages the corrected content, and replaces the commit
intent before retrying Git. Unexplained transaction drift remains refused.
No-change tasks need successful verification and record `no-change`, keeping
HEAD intact.

Both the commit and Markdown replacement are journaled. Re-run `complete` after
an interrupted transaction; it verifies identity, tree, subject, and ancestry
before finalizing. Drift is refused, never repaired by discarding user edits.
Do not reset state to bypass a failure. Locks and journal files are evidence.
Checked legacy tasks can be adopted at startup only with full commit Outcome
and Evidence matching the executable Verify commands; the helper verifies
commit subject, paths, and ancestry. Bare checkboxes are insufficient.

`audit` requires ordered evidence for every task, matching Markdown records,
a contiguous commit chain ending at HEAD, no active transaction, and a clean
recorded worktree. `report` emits JSON facts with actual branch/path, refreshed
identity, commits, pending tasks, and dirty state; `--markdown` is concise.
Neither command integrates or removes worktrees. Live skill installation and
publishing remain separate explicitly requested actions.

Approved changes and recorded execution decisions (see `execute-workflow.md`)
to pending-task details or decision prose use
`workflow.py revise <slug> --content <scratch-file>` while the plan matches its
recorded state. Revision preserves identity, task IDs/order, checked state, and
completed-task records. It may add new pending tasks after every completed or
active task, including fix-up children of a pending, assigned, or released
group. Adding one to the released group returns its assignment to `assigned`
under the same token. Existing group IDs, order, and membership stay fixed; new
pending groups may only be appended after the last group (see below).
It refuses a completion transaction in progress and journals its own
replacement. Retry `revise <slug>` without --content to finish
an interrupted approved revision; it never adopts unrelated drift.

# Execution groups (opt-in grammar)

A grouped plan uses only top-level group checkboxes with an explicit `Group:`
ID. Each contains one or more child tasks indented two spaces; child
metadata is indented four spaces. Group metadata precedes its children. Do not
mix groups and flat tasks or nest deeper. Group and child IDs share a unique
lowercase kebab-case namespace. Headings terminate metadata ownership; fenced
examples and continuation prose are preserved verbatim.

```markdown
# TODO: improve input handling

## Context and decisions

Reject invalid input before processing it.

- [ ] Integrate validation.
  - Group: validation
  - Commit: reject invalid input before processing it
  - Verify: ["python3", "-m", "unittest", "tests.test_input"]
  - Done when: request handling rejects invalid input.
  - [ ] Add validation rules.
    - Task: validation-rules
    - Paths: ["src/validation.py", "tests/test_input.py"]
    - Done when: valid and invalid input pass the acceptance checks.
  - [ ] Call the rules from the request handler.
    - Task: validation-wiring
    - Paths: ["src/handler.py", "tests/test_input.py"]
    - Done when: the handler refuses what the rules reject.
```

A group requires one Group ID, one Done when condition, and at least one Verify
argv array. It has no Paths or Task. New plans give every group a `Commit:`
subject (plus `Body:` under the same rules as tasks): a **squash group**. Its
children carry only Task, Paths, and Done when, never Commit, Body, or Verify.
Either every group of a plan has a Commit or none does; a plan without group
Commits is a legacy per-child plan whose children use the same executable
fields as flat tasks.

## Squash groups

Each squash group lands as exactly one commit. A child completion stages its
paths and makes a temporary WIP commit, `wip(<task-id>): squashed at group
completion`, with `--no-verify`: no verification and no commit hooks run per
child. `group-complete` runs the group Verify on the final WIP tree, journals
that head and tree, soft-resets to the group's start, and commits the same tree
with the group message, hooks enabled. Linters, type checks, and tests therefore
run once per group. The squash commit's parent, tree, and message are checked;
its hash becomes the group's `Outcome:` (or `no-change` when the WIP chain left
the tree untouched, in which case no commit is made).

The group subject must read as one natural summary of the whole group, never
a concatenation of child descriptions. Outside faur organization repositories
it is subject-only; in them it follows `<type>(<scope>): <summary>` with a
why-Body that may list the child changes and finding IDs. A group spanning
several components uses its dominant scope and names the others in the Body.
`group-begin` and `validate --runtime` refuse a pending group message that does
not conform. To reword it after release, `revise` may change only that released
group's Commit/Body; any other change needs a fix-up child.

Size squash groups by shared context and verification cost, never by the
commit count you want. Children are work steps, not commits: do not create
one-child groups to keep commits small; split only unrelated work or work that
needs separate investigation. `validate` warns when most groups have one child.
Intermediate states inside a group are never verified; only group commits are.

A refused squash commit (hook failure or message rejection) moves HEAD back to
the WIP head, restoring the WIP chain exactly, and returns the assignment to
`released` with the error. Add a fix-up child through `revise` (or reword the
group Commit), then retry. Hook edits remain in the worktree for review; the
next child begins only from a clean worktree. An interrupted squash resumes from
its journal: before the reset, after it (the index still holds the WIP tree), or
after the commit landed (adopted when parent, tree, and message match). `init --migrate` adds only missing child IDs,
preserving explicit IDs, indentation, group membership, and completion evidence.
`validate` reports separate task/group counts; `next` returns a child with its
`group_id`, source bounds, and indentation. Ordered children remain available to
existing commit/evidence consumers. Identity replacement leaves groups intact.

Children carry commit Outcome/Evidence (squash children: their WIP Outcome and
no Evidence); groups carry independent Evidence and, for squash groups, Outcome.
Completion must form an ordered prefix (except in parallel plans; see
"Parallel lane runtime"). A checked group requires every child
complete and successful matching group Evidence. A pending group may contain
completed children (including all its children), but cannot carry group Evidence.
No child can complete beyond the first uncheckpointed group. Pending children
cannot carry completion records. Legacy group checkpoints do not create commits;
squash checkpoints replace their children's WIP commits with the group commit.

Flat executable plans and schema-version-1 journals remain supported. Grouping
is explicit and must never be inferred or introduced into an in-progress flat
execution. Older readers reject the Group metadata/nesting instead of treating
a group as a commit task. Use the updated package for grouped plans.

# Parallel plans

A squash plan may let independent groups run at the same time. It opts in with
top-level metadata beside `Worktree:`, before the first checkbox, in plain and
faur plans alike:

```markdown
# TODO: improve input handling

Parallel: 3
Lane links: ["node_modules", ".venv"]
Merge json: ["messages/*.json"]

## Context and decisions

- [ ] Add the shared validation helpers.
  - Group: helpers
  - Commit: add shared validation helpers
  - Verify: ["python3", "-m", "unittest"]
  - Done when: the helpers are tested.
  - [ ] ...
- [ ] Validate requests with the shared helpers.
  - Group: requests
  - Commit: validate requests with the shared helpers
  - After: ["helpers"]
  - Verify: ["python3", "-m", "unittest"]
  - Done when: requests are validated.
  - [ ] ...
```

- `Parallel: N` is an integer from 1 to 8; absent means 1. `1` keeps the
  sequential protocol. N >= 2 requires a squash plan (every group has a
  `Commit:`); flat and per-child plans are refused. Prefer 3: every lane runs
  the project's Verify.
- `Lane links:` is a nonempty JSON array of repository-relative literal paths
  (no absolute path, `..`, backslash, glob character, `.`, or repetition):
  untracked dependencies, such as `node_modules` or `.venv`, that each lane
  links from the task worktree.
- `Merge json:` is a nonempty JSON array of repository-relative path patterns
  for JSON files that groups only add keys to, such as translation catalogs.
  They are merged key by key and left out of the conflict graph.
- `After: [...]` is optional group metadata, before the children: a nonempty
  JSON array of group IDs that must integrate first. It may name only earlier
  groups, each once; an unknown, later, or the same group is refused, and so
  is `After:` on a child.
- `Lane links:`, `Merge json:` and `After:` require `Parallel:` N >= 2.

Every parse enforces these rules, so `init`, `validate`, `validate --runtime`
and `revise` all refuse a plan that breaks one.

Two pending groups conflict when one names the other in `After:`, or when a
child path pattern of one overlaps one of the other. Overlap is deliberately
conservative, since a false positive only serializes two groups. Two patterns
overlap when they are equal, when either matches the other's literal text with
`fnmatch` (where `*` also crosses `/`), or when both contain glob characters
and the literal prefix of one, up to its first `*`, `?` or `[`, is a prefix of
the other's. So `src/*.ts` overlaps `src/app.ts` and `src/lib/**`, `*.json`
overlaps every glob, and `src/*.ts` does not overlap `docs/*.md`. A child path
matched by a `Merge json:` pattern is ignored on both sides. The schedule
trusts the declared `Paths`, so declare each child's completely.

A pending group is *ready* when every conflicting group earlier in plan order
has integrated and no in-flight group conflicts with it. Rounds are the greedy
layering of ready sets in plan order: round one is what is ready at the start,
the next is what becomes ready once the previous rounds integrate. Inspect the
schedule of any plan with:

```sh
python3 <skill-dir>/scripts/plan_file.py schedule <slug>
```

It prints JSON `{parallel, rounds, edges, hot_paths, widest_round, cpu_count,
suggested_parallel}` over pending groups:
`rounds` lists group IDs per round; each edge names its two `groups` (earlier
first), whether it comes from `after`, and the overlapping pattern pairs in
`paths`; `hot_paths` has `conflicting` and `merge_json` lists of patterns
declared by two or more groups, each with its `count` and `groups`, most shared
first. `suggested_parallel` is the widest round capped by half of `cpu_count`
(the CPUs this process may use) and 8, at least 1; 1 means lanes gain nothing.
`validate` logs a one-line rounds summary, with the suggestion, for parallel
plans.

How the runner executes the groups of such a plan in lanes (protocol 3: lane
commands, journals, lanes root, validation and revise rules) is described in
"Parallel lane runtime" below.

# Group assignment and checkpoint protocol

Grouped journals opt into `group_protocol: 1` (per-child commits), `2` (squash
groups) or `3` (squash groups in parallel lanes, see "Parallel lane runtime")
within execution schema 1. The rest of this section describes protocols 1
and 2. Old flat journals omit these optional fields
and retain flat behavior; revisions cannot switch between protocols, so plans
already in progress keep their per-child commits. A grouped journal
cannot be adopted from checked Markdown alone: retain its original checkpoint
state. Revisions preserve group IDs/order/membership, checked state, completed
content, child records, and group Evidence. They may append new pending groups
after the last existing group, even once every group is checked: each needs a
new unique ID and only new unchecked children, and keeps the plan's squash or
per-child mode. `group-next` then returns the first appended group and `audit`
requires its checkpoint. The acceptance fix-up round (`execute-workflow.md`)
uses this. Never implicitly regroup a flat run.

From the recorded task worktree, the coordinator calls:

```sh
python3 <skill-dir>/scripts/workflow.py group-next <slug>
python3 <skill-dir>/scripts/workflow.py group-begin <slug> --group <group-id>
```

`group-next` validates the completed child prefix and group checkpoints and
returns the next group plus any active assignment. `group-begin` requires clean
matching identity and returns a durable unique assignment token. Repeating it
for the same assigned group retains that token. Do not replace an interrupted
assignment or hold a filesystem lock throughout model execution. At most one
worker may edit; resume the recorded assignment after a stopped worker.

A worker supplies both scope arguments on every child operation:

```sh
python3 <skill-dir>/scripts/workflow.py begin <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/workflow.py complete <slug> --group <group-id> --assignment <token>
```

Missing/wrong/stale scope and advancement beyond the assigned group are refused.
Child path, staging, commit, evidence, and recovery checks still apply;
squash children skip verification and hooks. A child interruption retries that same scoped complete operation.

After the worker has returned and every child is journaled, the coordinator
judges group Done when and closes the assignment:

```sh
python3 <skill-dir>/scripts/workflow.py group-release <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/workflow.py group-complete <slug> --group <group-id> --assignment <token> --accepted
```

Release requires all children complete and no active child transaction. Released
assignments refuse further child operations. `--accepted` records the agent's
semantic judgment; the runner independently verifies the child record prefix,
contiguous commit ancestry, clean identity, and group Verify argv without a shell.
A squash group is then squashed as described above. The runner journals
checkpoint intent/evidence before atomically replacing Markdown, then records
the group checkpoint before exposing the next group. Legacy groups create no
extra commit. Worker prose/process success never replaces this checkpoint.

Failed verification, mutations, drift, and interrupted writes retain the exact
assignment, evidence, pending digest, and error. Retry the same group-complete;
checkpoint write recovery reuses successful journaled evidence and validates HEAD
and Markdown. Never clear locks automatically, reset state, skip a failed group,
or start a competing worker. Final audit requires every child and group record;
report includes pending groups, active assignment, checkpoints, and plan drift.

# Parallel lane runtime

A plan with `Parallel:` N >= 2 runs with `group_protocol: 3`; `start` also
journals the execution's `start_head`. N caps the lanes in flight unless the
execution sets its own cap: `workflow.py start <slug> --parallel <K>` (1..8,
above or below N) journals `lane_limit` on a new or resumed execution; K equal
to N clears it, and a resume without `--parallel` keeps it. Lowering it below
the lanes in flight only stops new dispatches. It is refused for a plan
without N >= 2, since an execution cannot switch to lanes. `group-next` and `group-begin` are
refused: the coordinator dispatches groups into lanes instead (the loop is in
"Parallel lanes" in `group-execution.md`).

**Lanes.** A lane is a detached `git worktree` created from the task HEAD at
`<lanes-root>/<repo-digest>/<slug>/<group-id>`, where `<lanes-root>` is
`${XDG_STATE_HOME:-$HOME/.local/state}/coding-skill/lanes` and `<repo-digest>`
the first 16 hex characters of the sha256 of the resolved common dir, outside
every working tree. A sidecar `<group-id>.json` beside it records the plan
path, common dir, slug, group and assignment, so plan commands run inside the
lane resolve the canonical plan. Each `Lane links:` entry is symlinked from the
task worktree: it must exist there and be Git-ignored in the lane by a pattern
without a trailing slash (a directory-only pattern such as `node_modules/`
does not match a symlink). Lanes are internal and temporary: no branch, not
faur tasks, never finished; the runner removes them.

**Journals.** The main journal `_plans/.state/<slug>.json` adds:

- `start_head`;
- `lane_limit`: the execution's `--parallel` cap, or null for N;
- `lanes`, by group ID: `{assignment, path, base, digest, status, exclusive,
  attempt}`, with `status` `dispatching`, `dispatched`, `integrating` or
  `requeueing`. An integrating lane holds `integration` (`phase` `started`,
  `picked`, `verified`, `committed` or `checkpointing`; `mode`
  `fast-forward`, `cherry-pick` or `no-change`; `error`); a requeueing lane
  holds `requeue`;
- `requeued`, by group ID: `{hint, ref, attempt, reason}` for groups waiting
  to rerun exclusively;
- `integration_order`.

Group records add `base`, `lane_commit`, `mode`, `attempt` and `requeued`;
their `start_head`/`end_head` are the task HEAD before and after integration.
Each lane's own journal, `_plans/.state/<slug>.lanes/<group-id>.json`, holds
its active child, child records and group phase (`assigned`, `released`,
`squashing`, `verified`), with a lock file beside it. Lane child operations
take only their lane lock, never the plan lock, and compare only the group
digest recorded at dispatch (the sha256 of `## Context and decisions` plus
that group's block), so other groups being checked or revised is not drift.
Coordinator commands take the plan lock first, then lane locks, never the
reverse.

**Commands.** Coordinator commands run from the task worktree; every operation
on a lane token runs from the lane path, including the coordinator's
`group-release` and `group-complete`:

```sh
# task worktree
python3 <skill-dir>/scripts/workflow.py lane-status <slug>
python3 <skill-dir>/scripts/workflow.py lane-dispatch <slug> --group <group-id>
python3 <skill-dir>/scripts/workflow.py lane-integrate <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/workflow.py lane-requeue <slug> --group <group-id> --assignment <token>
# lane path
python3 <skill-dir>/scripts/workflow.py begin <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/plan_file.py next <slug> --runtime
python3 <skill-dir>/scripts/workflow.py complete <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/workflow.py group-release <slug> --group <group-id> --assignment <token>
python3 <skill-dir>/scripts/workflow.py group-complete <slug> --group <group-id> --assignment <token> --accepted
```

- `lane-status` prints JSON: `parallel` (the plan's N), the effective
  `limit`, free `slots` under it, in-flight `lanes` (each
  with its lane `phase` and `commit`, and an integrating lane's `integration`
  as `{phase, mode, error}`), `ready` (dispatchable now, in plan order),
  `blocked` (group to blockers), `exclusive_pending`, `requeued` and
  `integrated`.
- `lane-dispatch` refuses a group that is not ready, a dispatch beyond the
  limit of lanes in flight, and a dirty task worktree. It journals the lane as `dispatching`
  before creating it, so a repeat resumes an interrupted dispatch, and removes
  a half-made lane on failure. It prints `{group_id, assignment, path, base,
  digest, status, exclusive, attempt, hint}`, where `hint` is the group's
  `requeued` entry or null. Repeating it for an in-flight group returns the
  same lane and token.
- In a lane, `begin` and `complete` use the lane journal, and `next --runtime`
  returns the lane's next child. Children are WIP commits in the lane; the
  plan Markdown is never written. `group-release` checks the lane's child
  chain; `group-complete --accepted` runs the group Verify and the squash
  inside the lane and journals phase `verified` with the commit (or
  `no-change`), tree, WIP head and evidence. A refused squash returns the lane
  to `released`.
- `lane-integrate` requires a `verified` lane and a clean task worktree, and
  journals its intent (task HEAD, lane commit, mode) before moving HEAD; a
  rerun resumes it. Modes: **fast-forward** (`git merge --ff-only`) when the
  task HEAD is still the lane base; **cherry-pick** otherwise
  (`cherry-pick --no-commit`, the group Verify again in the task worktree,
  then `git commit` with hooks, checking parent, tree and message); and
  **no-change**. It then checks the group and its children in Markdown (each
  child's Outcome is its lane WIP commit; the group's Outcome is the
  integrated commit or `no-change`, its Evidence the lane's Verify for
  fast-forward and no-change, the re-Verify for cherry-pick), appends the
  records, and removes the lane, sidecar and lane journal. Exit 0 prints the
  execution JSON.
  - A conflict, a failed or mutating re-Verify, a refused commit, or a hook
    altering the commit or worktree restores the task worktree
    (`reset --hard` to the journaled HEAD, then `git clean -fd`), keeps the
    lane commit under `refs/task-workflow/<slug>/<group-id>/attempt-<n>`,
    removes the lane and requeues the group as exclusive: exit 3, printing
    `{group_id, hint, ref, attempt, reason}`.
  - Any other error exits 2 and keeps the intent (`integration.phase`,
    `integration.error`): fix the cause and rerun the same command. A failed
    restore reports both errors; fix the task worktree and rerun.
- `lane-requeue` is for the coordinator, only after it confirms the lane's
  worker stopped. It accepts a `dispatching` or `dispatched` lane, resumes a
  `requeueing` one and refuses an `integrating` one. It keeps the lane's
  newest commit beyond its base (lane HEAD, else its journal) as the hint,
  removes the lane and requeues the group as exclusive, printing
  `{group_id, hint, ref, attempt, reason}`.

**Merge json.** Integration never writes repository config or
`info/attributes`. For a plan with `Merge json:`, it passes
`-c core.attributesFile=_plans/.state/<slug>.lanes/merge.gitattributes` (one
`<pattern> merge=task-workflow-json` line per pattern, deleted after each
attempt) and
`-c merge.task-workflow-json.driver="<python> <abs json_merge.py> %O %A %B"`,
naming the absolute `scripts/json_merge.py` path.

**Serial integration and exclusive groups.** While a lane is `integrating` or
`requeueing`, `lane-dispatch` and another lane's `lane-integrate` are refused
with `cannot dispatch|integrate <group> while lane <other> is integrating;
resume it first with lane-integrate --group <other>` (or `lane-requeue` for a
requeueing lane). A requeued group is listed under `exclusive_pending`; once
ready, it blocks new dispatch until no lane is in flight, then dispatches
alone with `exclusive: true` and the next `attempt`, and nothing else
dispatches while it runs. Its hint ref is deleted when it integrates and its
`requeued` entry moves into the group record. A group is requeued at most once:
a second integration failure keeps its lane `dispatched` and asks for a fix-up
child, and a second `lane-requeue` is refused with `already requeued once;
resume its lane with a fresh worker, or add a fix-up child to it with revise`.

**Validation.** Under protocol 3 checked groups need not form a prefix of
plan order. Their set must equal the integration records, in
`integration_order`, chained from `start_head` (each record's start HEAD is the
previous end HEAD; the last ends at HEAD). Each group's child records are
contiguous on its lane chain, from the lane base to its WIP head, checked like
squash children without ancestry against HEAD. `audit` also refuses in-flight
lanes, pending exclusive groups, leftovers under
`<lanes-root>/<repo-digest>/<slug>/`, lane worktree registrations, lane
journals and `refs/task-workflow/<slug>/*` refs. `report` adds `lanes` (with
`integration_phase`), `requeued` and `integration_order`; `--markdown` adds a
line for lanes in flight, requeued groups and the integration order.

**Revise.** Under protocol 3, `revise` takes every lane lock after the plan
lock; a lane locked by a running child operation fails it at once: retry. It
refuses while any lane is `integrating` or `requeueing`. It may add trailing
fix-up children to a pending or laned group, append groups, and edit pending
groups without a lane, and re-records each lane's group digest. A child added
to a `released` lane returns it to `assigned`; one added to a `verified` lane
reopens it (`git reset --soft <wip_head>` in the lane, phase back to
`assigned`, same token). It refuses any other change to a laned group
(`After:`, `Paths`, `Commit` included; `lane-requeue` the group first to reword
it), changing `Parallel:`, `Lane links:` or `Merge json:` while any lane
exists, and a revision that makes two laned groups conflict. Switching
`Parallel:` between 1 and N >= 2 is always refused.

**Finish and prune.** The worktree-workflow finish wrapper refuses, before
faur's dry-run and in every mode, a task whose plan journal has `lanes` or
whose lane directories remain (`plan <slug> still has parallel lanes: ...`).
`prune` skips such plans with `plan has parallel lanes: ...`.

# Persisted worker context

Every new grouped plan has exactly one `## Context and decisions` section
before its first group. Put the objective, settled constraints, cross-group
interfaces, and approved handoff decisions there. It ends at the next level-1
or level-2 heading (or first group); lower-level subheadings and fenced content
remain part of the section. Other introductory sections are not implicitly
included. Record later approved decisions through `workflow.py revise` in this
section, never only in a chat transcript.

The read-only helper emits JSON for an assigned worker:

```sh
python3 <skill-dir>/scripts/group_context.py <slug> --group <group-id> --assignment <token>
```

It returns validated canonical plan/journal/worktree/helper paths, immutable
identity, the active assignment, shared decisions, assigned group prose and
acceptance/Verify, only remaining child task bodies and executable fields, and
compact previous task/group completion facts. It omits old verification logs,
unrelated task bodies, and transcripts. The plan/journal paths locate the full
evidence. It creates no worktree and writes no plan, journal, or lock.

`--previous-limit` bounds previous facts (default 12, range 0..100 for each
kind); explicit omitted counts and `limits.truncated` report any omission.
`--max-chars` defaults to 60000; oversized handoffs fail without silently cutting
acceptance, decisions, or task metadata. Raise the limit or revise group size.
Output is deterministic across fresh processes. Missing identity, wrong/stale
assignments, plan drift, active completion/checkpoint transactions, locks, dirty
worktrees, or changes while reading are refused with recovery diagnostics.
A clean, begun child may resume with the same assignment and active task ID.

Worker returns must be concise: group/task IDs, outcomes, checkpoint status,
and approved handoff decisions; blockers name the exact pending operation and
artifact paths. The coordinator verifies the runner's records rather than
trusting prose. A completed-child/pending-group handoff can contain no remaining
children; acceptance and the coordinator checkpoint still remain necessary.

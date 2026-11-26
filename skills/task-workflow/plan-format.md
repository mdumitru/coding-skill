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
Completion must form an ordered prefix. A checked group requires every child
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

It prints JSON `{parallel, rounds, edges, hot_paths}` over pending groups:
`rounds` lists group IDs per round; each edge names its two `groups` (earlier
first), whether it comes from `after`, and the overlapping pattern pairs in
`paths`; `hot_paths` has `conflicting` and `merge_json` lists of patterns
declared by two or more groups, each with its `count` and `groups`, most shared
first. `validate` logs a one-line rounds summary for parallel plans.

How the runner executes the groups of such a plan in lanes (protocol 3: lane
commands, journals, lanes root, validation and revise rules) is described in
"Parallel lane runtime" below.

# Group assignment and checkpoint protocol

Grouped journals opt into `group_protocol: 1` (per-child commits) or `2` (squash
groups) within execution schema 1. Old flat journals omit these optional fields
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

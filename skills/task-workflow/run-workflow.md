# `run:` Mode

`run:` previews a plan's recorded task worktree, or any worktree or branch,
through a repository-owned lifecycle adapter. Skills stay generic: they hold no product names, endpoints,
credentials, database choices, sample paths, or application commands. The
repository's executables own dependencies, ports, configuration, data,
subprocesses, and cleanup. `scripts/preview_protocol.py` implements the
contract below with standard-library code only.

## Commands

`run: <name>` passes `<name>` verbatim to the helper, which resolves it in
this order and reports the choice as `source`:

1. `plan` — an executed plan `<name>` (one with an execution journal): its
   recorded task worktree. An incomplete execution is refused; resume it.
2. `worktree` — the one existing worktree whose faur name or branch is
   `<name>`, such as an impromptu task worktree created without a plan.
   Several matches are refused as ambiguous.
3. `created-worktree` — `run` only, faur workspaces only: an existing local
   or `origin/` branch `<name>` with no worktree is checked out through
   `faur worktree add <name> --json` (origin is fetched once when the branch
   is unknown locally). Plain repositories refuse with a checkout hint.

Anything else is refused; a plan with no journal and no matching worktree or
branch must be executed first. The helper never creates a branch, and
`status`, `logs`, `stop`, `reset`, and `accept` never create a worktree.

A bare `run:` together with exactly one `execute: <plan-slug>` in the same
request uses that slug (see below). A bare `run:` alone previews the worktree
containing the helper's working directory: run it from this conversation's
task worktree when one exists, else from the launch worktree. Never guess a
name from conversation context; a conflicting or ambiguous name is rejected.

Resolve `scripts/preview.py` by absolute path from this skill directory and
run it from any worktree of the repository; faur version-1 context validates
every resolved worktree:

```sh
python3 <task-workflow-dir>/scripts/preview.py run [<name>] [-- <start options>]
python3 <task-workflow-dir>/scripts/preview.py status [<name>]
python3 <task-workflow-dir>/scripts/preview.py logs [<name>] [--lines N] [--follow]
python3 <task-workflow-dir>/scripts/preview.py stop [<name>] [--teardown]
python3 <task-workflow-dir>/scripts/preview.py reset [<name>] [-- <start options>]
python3 <task-workflow-dir>/scripts/preview.py accept [<name>] [--execute-slug <slug>] [--rerun] [--timeout S]
```

Use the same `<name>` for later operations on one preview. The hostname label
is the name itself when it is kebab-case, otherwise a kebab-case derivation
(`feature/Login` becomes `feature-login.localhost`). The task ID is faur's
immutable task ID when the worktree has a task record, otherwise one derived
from the worktree identity. A created or non-task worktree has no faur finish
path that tears previews down: run `stop --teardown` before removing it, and
report the created worktree's path to the user.

A standalone run previews the worktree as-is, including uncommitted edits; it
never commits, stages, or changes plan checkboxes. Repeating `run` reuses a running,
ready runtime; a stopped runtime restarts with its retained data. Changing
start options requires `reset` or `stop` first. Start options after `--` must
match the repository protocol and travel as argv, never through a shell.

For a combined `execute: <slug>` plus `run:` request, record the intent first,
from the launch worktree, before `workflow.py start`:

```sh
python3 <task-workflow-dir>/scripts/preview.py intent --execute-slug <slug> [-- <start options>]
```

The intent lives beside the execution journal in `_plans/.state/` and survives
retries and compaction; `workflow.py report` shows it as `run_intent`. For grouped plans, the coordinator retains this intent across fresh workers
and manual fresh-session continuations. Workers never start previews. After
every child and group checkpoint and the execute workflow's final audit pass, run:

```sh
python3 <task-workflow-dir>/scripts/preview.py run --execute-slug <slug>
```

It re-audits, starts or reuses the preview with the recorded options, and marks
the intent discharged. Retrying never starts a second runtime.

Each command prints one JSON report: plan slug, hostname, immutable task ID,
canonical worktree, runtime ID, phase, status, readiness, services, redacted
details, record path, and monotonic duration. Report the URLs only from a
successful run. Failures exit 2 with a bounded stderr diagnostic; a failed or
interrupted startup keeps its runtime record and partial resources, so retry
`run` or clean up with `stop --teardown`. An interrupted stop or teardown must
be finished with the same command before the runtime can start again.

## Repository protocol

A supporting repository provides, inside its task worktree, a directory named
worktree-tools containing real executable files `start`, `status`, `logs`,
`stop`, and `reset`, plus a protocol.json file:

```json
{
  "schema_version": 1,
  "adapter": "example-kind",
  "start_arguments": [{"name": "--example-option", "value": true}],
  "pairing": {"group": "example-group"},
  "acceptance": {"timeout_seconds": 3600}
}
```

`adapter` is a kebab-case kind. `start_arguments` (optional) declares the only
long options accepted after `--`; `value` says whether one value follows.
`pairing` (optional) declares a cooperating-service group. `acceptance`
(optional) declares the acceptance step described below; `timeout_seconds` is
an integer from 60 to 43200, and a declared step also requires a real
executable `accept` in worktree-tools. Without `acceptance`, `accept` is never
required. Unknown fields,
another schema version, or a missing/non-executable/symlinked entrypoint fail
with an actionable diagnostic. Entrypoints may use repo-owned shared modules.

Every entrypoint receives argv directly, never through a shell:

```text
<tool> --plan-slug SLUG --hostname SLUG.localhost --task-id ID --state-dir ABSOLUTE_PATH [--json] [operation options] [-- start options]
```

Machine-readable operations accept `--json`. `logs` supports bounded output and
an explicit follow option. `stop` preserves restartable data; `stop --teardown`
quiesces and deletes every resource the runtime owns; `reset` tears down, then
recreates fresh state. Stopping already stopped or absent owned resources is a
successful no-op. `start` and `reset` must be idempotent for one runtime ID, so
a retry after interrupted startup reuses partial resources. Diagnostics go to
stderr; credentials never appear in output. The runtime ID is also exported as
`WORKTREE_RUNTIME_ID` for adapters to echo.

Adapters may connect previews to pre-existing shared services. They configure
the preview-side routing and probe/report those dependencies, but a preview
lifecycle must not restart, reconfigure, or tear down a shared service. Only
resources created for the runtime are owned by `stop --teardown`. If a shared
dependency cannot provide complete application behavior, report that fact in
`readiness.detail` and application-specific `details`; the repository's live
acceptance test owns deeper functional verification.

## Response envelope

```json
{
  "schema_version": 1,
  "operation": "start",
  "success": true,
  "plan_slug": "SLUG",
  "task_id": "IMMUTABLE-ID",
  "worktree": "/canonical/task/worktree",
  "runtime_id": "rt-…",
  "status": "running",
  "readiness": {"ready": true, "detail": "short text"},
  "services": [{"name": "web", "url": "http://SLUG.localhost:PORT/", "port": 1234}],
  "pairing": {"group": "example-group"},
  "details": {}
}
```

`status` is one of starting, running, stopped, absent, or failed. Identity
fields must equal the runner's expectations, otherwise the response is a
foreign identity. Service names and ports are unique; URLs use http(s) on
exactly the plan hostname with no embedded credentials. Application-specific
data belongs in `details`, which reports redact and bound. Startup succeeds
only for a successful, running, ready response with at least one service and a
`pairing` that echoes the declared group (or is absent when none is declared).

## Acceptance

`accept` tests a preview end to end through the repository's own
`worktree-tools/accept`. It resolves `<name>` like `status`. With
`--execute-slug <slug>` it first audits that execution, as
`run --execute-slug` does. A repository without protocol.json or without a
declared `acceptance` prints `"acceptance": "not-declared"`, exits 0, and
starts nothing.

Otherwise, holding an `fcntl.flock` on `acceptance.lock` in the runtime
directory for the whole run (a held lock means another run is in progress:
exit 2), the runner:

1. Recovers an attempt still `running` behind the free lock: its runner died,
   so it becomes `interrupted`, does not count, and the same attempt number
   runs again. Leftover output moves aside to `attempt-N.interrupted-K/`.
2. Applies the attempt cap (`--execute-slug` only): at most 2 completed
   attempts (`passed`, `failed`, or `error`) per journal. A third is refused
   with exit 2 unless `--rerun`, which only an explicit user request
   authorizes. A standalone `accept` has no cap.
3. Refreshes the preview so it runs the commit under test. When the target
   worktree's `git rev-parse HEAD` differs from the journal's `preview_head`,
   or none is recorded, it stops the preview keeping its data, starts it again
   with the recorded start options (else the run intent's), and records the new
   `preview_head`. When they are equal it reuses a ready running preview or
   starts a stopped one. A standalone `accept` on a dirty worktree tests the
   working tree, and the result's `note` says so.
4. Creates `acceptance/attempt-N/` (mode 0700) in the runtime directory and runs
   the adapter with the standard lifecycle argv plus the attempt and that
   directory:

   ```text
   accept --plan-slug SLUG --hostname SLUG.localhost --task-id ID --state-dir ABSOLUTE_PATH --json --attempt N --output-dir ABSOLUTE_PATH
   ```

   The adapter writes its reports only inside `--output-dir`; the runner keeps
   the adapter's stderr there as `adapter-stderr.log`. The adapter runs with
   the declared `timeout_seconds`; `--timeout` may only lower it, and the
   runner adds no limit of its own. On timeout the runner kills the process
   group it started for the adapter; it signals nothing else.

The adapter answers with one envelope on stdout:

```json
{
  "schema_version": 1,
  "operation": "accept",
  "success": false,
  "plan_slug": "SLUG",
  "task_id": "IMMUTABLE-ID",
  "worktree": "/canonical/task/worktree",
  "runtime_id": "rt-…",
  "status": "failed",
  "summary": {"passed": 41, "failed": 1, "flaky": 0, "skipped": 2},
  "failures": [{"title": "short failure title", "location": "where it failed"}],
  "report": {"path": "/ABSOLUTE/OUTPUT/DIR/report-file"},
  "details": {}
}
```

Every field is required. `status` is `passed`, `failed`, or `error`, and
`success` must equal `status == "passed"`. Identity fields must match, as for
lifecycle responses. `summary` holds non-negative integer counts. `failures`
lists at most 100 items of bounded `title` and `location` (a string or null).
`report.path` is an absolute path to an existing file or directory strictly
inside `--output-dir`; `report` may be null only for `error`. `details` is
redacted and bounded like lifecycle details. Exit 0 is required for `passed`
and `failed`; any other exit, a reported `error`, an invalid envelope, a
missing report, or a timeout yields `error`.

The runner prints one JSON report like `run`, plus `acceptance` (`passed`,
`failed`, `error`, or `not-declared`), `attempt`, `summary`, `failures`,
`report`, `preview_restarted`, the preview `services`, `head`, `journal`,
`output_dir`, `error`, and the adapter's redacted `adapter_details`. Exit codes:
`passed` and `not-declared` exit 0, `failed` exits 1, and `error` exits 2, as
does any refusal (held lock, attempt cap, failed audit, failed preview start)
with a stderr diagnostic. With `--execute-slug`, a `passed` result also
discharges a pending run intent for that slug, since the preview is left
running.

The journal acceptance.json (mode 0600, replaced atomically) holds
`schema_version`, `plan_slug`, `preview_head`, and `attempts[]`; each attempt
records `n`, `head`, `started_at`, `ended_at`, `status` (also `running` or
`interrupted`), `summary`, `failures`, `report`, and `error`. Corrupt or
symlinked journals are preserved and refused. No plan lock is held while the
adapter runs.

## Identity and hostname

The hostname is exactly `<plan-slug>.localhost`, even when faur chose a
suffixed worktree such as `<plan-slug>-2`. The runtime ID is a deterministic
digest of the Git common directory, immutable task ID, and plan slug, so
retries and restarts reuse one runtime. Plain repositories have no faur task
ID; the runner derives a stable one from the recorded execution identity.

A machine-level registry under `$XDG_STATE_HOME/coding-skill/preview-hostnames`
(default `~/.local/state/...`, mode 0700) holds one claim list per hostname.
An independent runtime claiming a held hostname is refused with the owner's
worktree and record path. Runtimes declaring the same pairing group may share
it; the adapter must echo that group to verify the pairing. Claims are released
only by their own runtime after verified teardown.

## Durable runtime state

Runtime records never live in tracked sources or `_plans/.state/`:

- faur workspace: `<workspace>/_runs/<plan-slug>/`
- plain repository: `<repo>/.worktree-runs/<plan-slug>/`, kept ignored through
  the repository's local exclude file

Each directory holds a runtime record (mode 0600), an O_EXCL lock, and a
`state/` directory (mode 0700) passed as `--state-dir`; repositories that
declare acceptance also get acceptance.json, `acceptance.lock`, and
`acceptance/attempt-N/` there, beside the runtime record and never in
`_plans/.state/`. Only adapters store
secrets, in their own permission-restricted files under that directory.
Records carry schema version, runtime and task identity, canonical worktree,
adapter kind, phase, validated start options, and redacted services. They are
replaced atomically. Corrupt, foreign, or symlinked state and leftover locks
are preserved and reported, never discarded. The runner never signals
processes itself, except killing a timed-out `accept` adapter's own process
group; adapters own their processes and verify their own PIDs.

# PR Workflow

Shared between Codex and Claude.

Run this **only when the user explicitly asks for a pull request** — "PR this",
"open a PR", "make a pull request", or a `fix-issue:` request, which asks for a
PR closing its issue. Finishing a task, a passing test run, or a
clean worktree is never a reason to push or open a PR on your own.

`faur pr` does the work: it fetches the destination, checks the branch is
replayable onto it, pushes, generates the body from the commit subjects, and
calls `gh`. **Your job is to write the title, call the tool, and rebase when
it says the destination moved on** (step 5), then append the repository's PR
template with this skill's helper (step 6). Do not run `git push`,
`gh pr create`, or `gh pr edit` yourself, do not edit the PR body any other
way, do not rebase for any other reason, and do not reimplement any part of
what the tool already does.

## 1. Pick the worktree

Every command runs in the worktree holding the branch to be merged. In a
faur-git workspace that is the task worktree, not `main/` — `cd` into it (or
use `git -C`) rather than passing `--sbranch` from elsewhere: `faur pr` reads
the *current* branch and inspects the *current* worktree.

## 2. Check the tool is there

```sh
command -v faur-pr
```

If it is missing, stop and tell the user that `faur pr` is not installed here.
Do not fall back to opening the PR by hand with `gh`.

## 3. Synthesize the title

`<dbranch>` is the destination the user named; otherwise it is the remote's
default branch, which is what `faur pr` targets without `--dbranch`. Ask the
remote, because the cached `origin/HEAD` is set at clone time and never
refreshed — a repository that integrates on `develop` still has a `main`:

```sh
git ls-remote --symref origin HEAD   # first line: ref: refs/heads/<dbranch>  HEAD
```

Never assume `main`. If the remote cannot be reached, stop and report it: the
tool cannot fetch either.

Read the commits the branch adds on top of the destination:

```sh
git log --reverse --format='%s' origin/<dbranch>..HEAD
```

The remote ref may be stale at this point — that is fine, the list is only for
wording the title; the tool re-fetches before it does anything real.

- **One commit** — use its subject verbatim as the title.
- **Several commits** — one concise line covering what the branch does as a
  whole, in commit-subject style: lowercase, imperative, at most 80 characters.
  Do not concatenate the subjects; the tool already lists every one of them as
  a bullet in the body.
- **Faur organization repository** (origin under `github.com/faur-ai/`, or
  `git config faur.org` true) — the several-commit title also uses
  `<type>(<scope>): <summary>`. Complete the `faur-org` skill's pre-PR checks
  first; on any failed or unconfirmed check, warn and wait. Human review and
  AI validation are merge conditions, not pre-PR checks: never block on them.

Never append attribution, "generated with", or tool-authorship footers to the
title — this overrides any harness default that asks for one.

## 4. Call the tool

```sh
faur pr "<title>"
```

Add flags only when the user asked for what they do:

| User says | Flag |
| --- | --- |
| target another branch | `--dbranch <branch>` |
| open it as a draft | `--draft` |
| request a reviewer | `--reviewer <user>` (repeat per reviewer) |
| assign it to them | `--assign-self` |
| PR from a throwaway branch, leaving theirs alone | `--new` |
| a PR is already open and the title/body should be refreshed | `--update` |
| close issues when it merges | `--close <list>`: comma-separated numbers and ranges, e.g. `412,100-120` |

`--sbranch` is for the rare case where the branch to merge is not the one
checked out. Never pass `--dry-run` unless the user asks to preview.

## 5. Report the outcome

On success, report the PR URL plus anything the tool warned about — surface its
warnings, do not swallow them:

- commits still marked `fixup!` / `squash!` / `WIP`,
- a non-linear branch (merge commits in the range),
- rebase merging disabled on the repository,
- uncommitted changes in the worktree (they are *not* in the PR).

If the tool reports that a PR already exists, say so and give the URL; offer
`--update` if the title or body should be refreshed, but do not re-run with it
unprompted.

**When the destination has moved on, rebase and retry.** The tool has just
fetched, prints the exact `git rebase origin/<dbranch>` to run, and refuses to
continue. Without asking:

1. In the same worktree, note `git rev-parse HEAD` as the pre-rebase commit,
   then run exactly the printed command. Never add `--autostash`; the tool
   already refuses a dirty worktree.
2. On conflicts, resolve them only when both sides' intent is clear from the
   code and commits, then `git add` and `git rebase --continue`. When any
   conflict is ambiguous or touches behaviour you cannot verify, run
   `git rebase --abort`, report the conflicting paths, and wait.
3. Rerun the repository's checks, since the branch now builds on new code: its
   documented test command (in faur organization repositories, the `faur-org`
   pre-PR checks). If one fails, stop with the branch rebased and report the
   failure together with the pre-rebase commit to restore.
4. Rerun the same `faur pr` command. Its push of the rewritten branch uses
   force-with-lease on its own — never push or force by hand.

Do this at most twice per request; if the destination moves again, report and
wait. Report every rebase with the PR: onto which commit, and which conflicts
you resolved and how. With `--sbranch` (the branch is not checked out here),
do not rebase: relay and wait.

**Any other non-zero exit: stop.** Relay its message verbatim and wait for the
user — do not force anything through or open the PR another way. That covers a
dirty worktree, a detached HEAD, a missing `origin`, and `gh` not being
authenticated.

## 6. Append the repository's PR template

`faur pr` writes the body from the commits and has no body option, so the
repository's pull request template (a `pull_request_template` Markdown file
in `.github/`, the root, or `docs/`, often a checklist) would never reach the
PR. Whenever
`faur pr` exited 0 having created a PR or refreshed one with `--update` — the
refresh rewrites the body and drops the template — run, from the same
worktree, this skill's helper by absolute path:

```sh
python3 <pr-workflow-dir>/scripts/pr_template.py <pr-url> [--tick '<item text>' ...]
```

Skip it under `--dry-run` and when the tool only reported an existing PR. The
helper appends the template between hidden markers through `gh api`, does
nothing when the repository has no template, and is idempotent: it replaces
its own section, keeps every box already ticked there, and ticks in place
instead of duplicating when someone already pasted the checklist unmarked.

**Ticking.** Leave every box empty unless it is verifiably true. Follow any
rule the repository's own instructions give for its checklist. Otherwise pass
`--tick` (a substring matching exactly one item) only for an item you can
confirm from this session: for example, that you ran the change's tests or
exercised it, or that it was planned with the skills an item names. Never tick
an item that attests to the human author's own work, such as having read or
understood the diff. Prefer `--dry-run` first when unsure which text matches.

A non-zero exit leaves the PR open with the tool's body: report its `error`
with the PR URL and do not retry another way. Report what was appended and
which items were ticked.

## 7. Delete the local `--new` branch

`--new` — passed explicitly, or implied when the source branch is the
destination (the tool then says it is "opening the PR from a new branch") —
creates a local `<user>/pr-<first>-<last>` (or `<user>/pr-<sha>`) branch, never
checks it out, and pushes it with upstream tracking. Once `faur pr` exits 0
with a PR URL (not under `--dry-run`), delete that local branch, taking its
exact name from the tool's "Creating branch …", "Reusing existing branch …",
or "Pushing … to origin" line:

```sh
git branch -d <user>/pr-…
```

Use only `-d`: Git allows it because the branch matches its pushed upstream.
If it refuses (not pushed, or checked out somewhere), keep the branch and warn;
never fall back to `-D`. Never delete the source branch this way, and leave
the remote branch alone — the PR needs it. Report the deletion with the PR URL.

## 8. Remove a shipped task worktree

The usual flow is `execute:` → `finish` → PR from the integration branch. When
the user instead asks for a PR straight from an `execute:` task worktree that
was never finished — `faur worktree context <name> --json` reports a valid task
record — the PR request also authorizes removing that worktree once the PR is
open. Only after `faur pr` exits 0 with a PR URL (not under `--dry-run`), run
the `worktree-workflow` skill's finish wrapper in remove mode (after step 7,
when `--new` was used), by absolute
path, from another worktree of the workspace:

```sh
python3 <worktree-workflow-dir>/scripts/finish.py <task-name> --remove --dry-run
python3 <worktree-workflow-dir>/scripts/finish.py <task-name> --remove
```

It tears down the task's repository previews, then runs `faur worktree
remove`: no integration into the launch branch, the worktree directory goes,
and the task record is archived as removed. Faur safe-deletes the local branch
— it succeeds when the push left it matching its upstream, otherwise faur keeps
the branch and warns; never add `--force`. Remote branches are untouched.

Never remove the launch worktree, a non-task worktree, or one the user wants
to keep ("PR it but keep the worktree"). If the dry-run or teardown fails, or
faur refuses (uncommitted or untracked files), the PR stays open and the
worktree stays: relay the message and wait. Report the PR URL and the removal
result together.

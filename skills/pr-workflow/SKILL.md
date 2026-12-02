---
name: pr-workflow
description: Use when the user explicitly asks to open a pull request ("PR this", "open a PR", "make a pull request") for the current branch. Synthesizes the PR title from the branch's commits and opens the PR by calling `faur pr` from the worktree holding the branch — the tool fetches, checks rebase-readiness, pushes, writes the body, and calls `gh` — then appends the repository's PR template checklist. Never triggers on its own — only on an explicit request.
---

# PR Workflow

Follow `pr-workflow.md` in this skill directory for the full details.

In short:
- Only ever run this when explicitly asked. Never push or open a PR otherwise.
- `faur pr` does the whole job. Your part is the title, the call, and the
  rebase it asks for. Never run `git push`, `gh pr create`, or `gh pr edit`
  yourself, and never rebase for any other reason.
- Run it from the worktree holding the branch — it reads the current branch.
  If `faur-pr` is not installed, stop; do not fall back to `gh` by hand.
- Destination: the branch the user named, else the remote's default branch
  from `git ls-remote --symref origin HEAD` — never assume `main`.
- Title: for a single commit, its subject verbatim; for several, one concise
  lowercase imperative line of ≤80 chars. The tool writes the body itself as a
  bullet per commit subject. Never add attribution or "generated with" footers.
- After `faur pr` creates a PR or refreshes it with `--update`, append the
  repository's PR template (checklist) with `scripts/pr_template.py <pr-url>`
  — the only sanctioned body edit. Tick (`--tick '<item text>'`) only items you
  verified this session and the repository allows; never an item attesting the
  human's own review of the diff. No template: it does nothing.
- In faur organization repositories, titles use `<type>(<scope>): <summary>`
  and the `faur-org` pre-PR checks run first; reviews and AI validation are
  merge conditions and never block opening the PR.
- Flags (`--dbranch`, `--draft`, `--reviewer`, `--assign-self`, `--new`,
  `--update`, `--close`) only when the user asked for what they do. A
  `fix-issue:` request is an explicit PR request and passes `--close <number>`.
- "The destination moved on, rebase needed": run the printed
  `git rebase origin/<dbranch>` yourself, resolve only clear conflicts (else
  abort and wait), rerun the repository's checks, and rerun `faur pr` — at
  most twice. Any other non-zero exit: stop, relay, and wait; never force.
- Report the PR URL and surface every warning the tool printed.
- After a successful `--new` run (explicit, or implied because the source is
  the destination), delete the local `<user>/pr-…` branch the tool created with
  `git branch -d` — never `-D`. The pushed remote branch stays.
- PR of an unfinished `execute:` task worktree (the user skipped `finish`):
  once `faur pr` succeeds, the same request also removes that worktree through
  the `worktree-workflow` finish wrapper's `--remove` mode — previews torn
  down, no integration. A failed PR or `--dry-run` keeps it.

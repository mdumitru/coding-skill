---
name: agent-baseline
description: Mandatory baseline conventions for every conversation — terse replies without politeness or filler, concise decision-focused completion reports, prominent user-attention warnings, robust reusable Python (logging, exception handling, edge-case guards, argparse, script shebang), and strict commit style (one short subject, no body or attribution trailers). Apply throughout each session unless explicitly overridden by repository-local instructions such as AGENTS.md, or by the faur-org skill in faur organization repositories.
---

# Agent Baseline

Follow `baseline.md` in this skill directory for the full details.

Every rule in the baseline is mandatory. Repository-local instructions such as
`AGENTS.md` or `CLAUDE.md` take precedence when they explicitly conflict.

In short:
- Keep every reply minimal: answer first, no politeness, apologies, preamble,
  recap, or repetition. When corrected, say at most "I was wrong." and give
  the fix.
- Give concise completion reports that mention material decisions, not routine
  implementation details.
- Clearly label anything needing user attention and end that response with the
  fixed warning footer defined in the baseline.
- Before any check, test, build, commit, PR, or `faur`/workflow command,
  source the worktree's `.venv/bin/activate` in the same shell invocation
  (an `execute:` task worktree without its own `.venv` reuses `main`'s).
- Write robust, reusable Python; defer to the current repo's conventions.
- Never, ever commit TODO files or otherwise include them in Git history.
- Commit with exactly one lowercase, imperative-mood subject of at most 80
  characters. Do not add a body unless explicitly requested. Never add
  `Signed-off-by`, `Co-Authored-By`, or other attribution trailers.
- In faur organization repositories (origin under `github.com/faur-ai/`, or
  `git config faur.org` true), the `faur-org` skill overrides this baseline
  where they conflict, including the commit format.

---
name: faur-org
description: Mandatory faur organization development guidelines in every repository whose origin remote is under github.com/faur-ai/ (or whose `git config faur.org` is true) — `<type>(<scope>): <summary>` commits with a why-body, a test with every feature or fix, docs under docs/, faur-middleware integration, metrics and accuracy/performance benchmarks, ADRs, tracking issues, pre-PR checks, and semver tag releases. Overrides agent-baseline wherever they conflict in those repositories.
---

# Faur Organization Guidelines

`guidelines.md` in this skill directory is the full organization text. Read it
before the first change in a faur repository. Its linked documents (RFC/ADR and
logging guidelines) live in the private `faur-ai/faur-org` repository; read
them with `gh` when a task touches ADRs or logging.

## When it applies

A repository is a faur repository when `git config --type=bool --get faur.org`
prints `true`, or, with that key unset, when `git remote get-url origin` is
under `github.com/faur-ai/`. `faur.org=false` opts a repository out. The
deterministic commit checks use the same rule.

## Precedence

In a faur repository these rules override `agent-baseline` where they
conflict. Everything else in the baseline still applies: reply style,
warnings, typed robust Python, never committing TODO or plan files, no
attribution trailers, and never pushing or opening a PR unprompted. A
repository's own `AGENTS.md` or `CLAUDE.md` still wins on explicit conflict.

## Commits

- Subject: `<type>(<scope>): <summary>`, type one of `feat`, `fix`, `docs`,
  `test`, `refactor`, `perf`, `ci`, `build`; scope required; summary
  lowercase and imperative; whole subject at most 80 characters.
- Always a body after one blank line explaining why the change was needed,
  wrapped at 72 columns. Never attribution or certification trailers.
- One logical change per commit. A `feat` or `fix` commit includes its test.
- In `plan:` groups (squash groups: one commit each), write the conventional
  subject in the group's `Commit:` and the why in a one-line `Body:`; the
  runner wraps it and refuses non-conforming groups. A group's commit is its
  logical change; a `feat` or `fix` group includes its tests.

## Development

- Tests: pytest for Python; large features also need e2e tests.
- Docs live under `docs/`, change in the same PR as the code (otherwise a
  `docs(...)` commit), link to sources instead of copying code, and stay at
  most one page per entry. README.md covers setup, running, and tests.
- Python projects use faur-middleware for configuration (config.py),
  executors (executor.py), and the service app (app.py) instead of ad-hoc
  configuration or process pools; for services this replaces the baseline's
  `argparse` default. Follow the repository's pre-commit configuration (Ruff,
  Black, mypy, gitleaks).
- New computation is exposed through metrics; anything with an accuracy
  component joins the accuracy and performance benchmarks, with reference
  results in the docs.
- Releases happen only by pushing a semver `X.Y.Z` tag. Never create or push
  tags unless explicitly asked.

## Human steps

The agent cannot satisfy these; flag them with the baseline warning when they
apply and are not evidently done:

- an ADR reviewed by another person before a new project or large feature;
- a tracking issue with estimates before starting a feature.

## Before a PR

When asked to open a PR, check before calling `faur pr`:

1. pre-commit hooks, unit tests, and e2e tests pass;
2. accuracy and performance results are current where the change affects them;
3. at most 2000 changed lines excluding docs and tests, e.g.
   `git diff --shortstat origin/<dbranch>...HEAD -- . ':!docs' ':!tests'`,
   where `<dbranch>` is the PR destination as `pr-workflow` resolves it (the
   remote's default branch unless the user named one, never assumed `main`);
4. the docs contain the steps an AI agent needs to test the feature.

Run what can be run. If anything fails or cannot be confirmed, warn and wait
for the user's decision before opening the PR.

## Before a merge

These are conditions for accepting a PR, not for opening one. They happen on
the open PR, so never treat their absence as a failed pre-PR check, warn about
it, or wait on it when asked to open a PR; this holds even where
`guidelines.md` words them as "before opening" or "before submitting" a PR:

- human review of the diff and of new documentation;
- an AI validation pass, where an agent tests the feature from the docs' test
  steps and looks for problems.

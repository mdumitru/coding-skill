# Development guidelines

These guidelines apply to all production repos. The reference repo is
[faur-template](https://github.com/faur-ai/faur-template). It provides the
standard setup of a Faur project:

- **pre-commit hooks**: linting (Ruff, Black), type checking (mypy), secret
  scanning (gitleaks) and file checks on every commit; unit tests (pytest) on
  every push. See `.pre-commit-config.yaml`.
- **GitHub workflows**: tests and quality checks on PRs (via the reusable
  `python-ci.yml`), reviewer assignment, notifications and OpenAPI
  publishing. See `.github/workflows/`.
- **Project structure**: see docs/service.md.
- **Docker setup** for development, with automatic reload on source changes.
  See `deploy/`.
- **faur-middleware integration** (Python projects): configuration
  (config.py), executors (executor.py, for running process pools) and the
  service app (app.py, for health probes, metrics, etc.).

It's important to go through the repo and understand all the parts. For any
questions, turn to Vlad, Mihai or Gabi.

# Starting a new project

Before starting a project or a large feature, you must write an ADR that
explains the implementation, and it must be reviewed by another person. See
the [RFC/ADR guidelines](https://github.com/faur-ai/faur-org/blob/main/guidelines/rfc_adr.md).

Python projects must integrate faur-middleware from the start, using its key
features: executors (running jobs on queues), clients and configuration.

A project must have five components:

1. the source
2. the tests, including e2e tests
3. the documentation
4. accuracy measurement scripts and reference annotation (diverse enoguh)
5. performance measurements and estimates

# Must know for development

Any PR must respect the commit guidelines, testing, documentation and metrics.

## Commits

Each commit must contain one logical change and use this format:

```
<type>(<scope>): <summary>

<body: why the change was needed>
```

The type must be one of:

- `feat`: a new feature
- `fix`: a bug fix
- `docs`, `test`, `refactor`, `perf`, `ci`, `build`

Example:

```
fix(auth): stop logging out users after token refresh

The refresh handler was replacing the access token but not the
refresh token, so the second refresh always failed and kicked the
user back to the login screen.
```

## Before opening a PR

All pre-commit checks, unit tests, e2e tests, accuracy and performance results
must be conform. At least the git diff must be human validated. One PR must be
limited to at most 2k lines of code changes (not incl docs, tests).

## Testing

Every commit that adds a feature or fixes a bug must include a test. Python
projects must use pytest. Large features must also include e2e tests.

E2e tests are a form of testing the entire application in a real scenario. For
example, for the web platform Forge, e2e tests are a set of PlayWright tests
that use a browser to interact with the application.

### AI Testing

Before submitting a PR, the feature must be well tested and include the
necessary steps for the AI to test it into the docs. The PR must be at least
run through an AI validation, where an agent is asked to test the feature and
find problems.

## Logging

Every project must follow the
[logging guidelines](https://github.com/faur-ai/faur-org/blob/main/guidelines/logging.md).

## Documentation

Every feature must include documentation that is concise and reviewed by a
person. Documentation must live under `docs/`. Documentation should include key
design choices, architecture, performance and accuracy results, API description
if the case

Rules:
- Docs are changed on the same PR as the code they describe, otherwise it's the doc(..) type commit.
- Link to source files instead of copying code
- A doc entry should be the equivalent of **one page at most**

README.md must briefly cover
how to set up the project, run it and run the tests, and link to the rest of
the docs.

## Project tracking

Before starting working on a feature we must introduce an issue that will be
used in project tracking including the estimates.

## Accuracy and performance

Any feature inteoduced that has an accuracy component must be integrated into
the projects accuracy and performance benchmarks.

If the artifacts are too large for a Github repo or sensitive will be stored on
hugging face.

Reference accuracy and performance results are stored in the documentation.

## Metrics

Any feauters that implies computing should be part of the metrics. For python
projects we have metrics integration via faur-middleware, for example the
executor provides metrics for every stage in the pipeline it executes.

## Releases

We use release-based versioning following [Semantic Versioning](https://semver.org/),
with git tags of the form `X.Y.Z`:

- `X` (major): breaking changes.
- `Y` (minor): new features, backwards compatible.
- `Z` (patch): bug fixes, backwards compatible.

Releases are made only by pushing a tag. On each tag, a new image is built,
pushed to the registry and run through staging.
